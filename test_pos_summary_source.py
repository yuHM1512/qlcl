"""Thống kê lỗi theo mốc (/api/qc/input/pos-summary): "Kiểm" lấy từ nguồn sản lượng.

- Chuyền bệt: Sheet 2h (qc_flat_output.slots); mốc chưa có số → chờ số, không tính TL/đại trà.
- Chuyền treo: MES theo mốc qua app chuyền treo (hanging_output_live).
- Kế hoạch nhập tay: giữ số QC bấm.
Dữ liệu DB được rollback.

Run: .venv/Scripts/python.exe -m unittest test_pos_summary_source -v
"""
import json
import logging
import unittest
from unittest.mock import patch

import psycopg2
from fastapi.testclient import TestClient

import hanging_output_live
import main
from test_qc_roles import TransactionConnection

logging.getLogger('httpx').setLevel(logging.WARNING)

PLAN = -931001
DAY = '2026-11-30'
STATION = 'QC kiểm thành phẩm'
B1, B2, B3 = '7H30 - 9H30', '9H30 - 11H30', '12H30 - 14H30'


def at(hhmm):
    return f'{DAY} {hhmm}:00+07'


class PosSummarySourceTest(unittest.TestCase):
    def setUp(self):
        hanging_output_live.clear_cache()
        self.addCleanup(hanging_output_live.clear_cache)
        self.conn = psycopg2.connect(main.DATABASE_URL)
        self.addCleanup(self.conn.close)
        self.addCleanup(self.conn.rollback)
        p = patch.object(main, 'get_db_connection', return_value=TransactionConnection(self.conn))
        p.start()
        self.addCleanup(p.stop)
        with self.conn.cursor() as cur:
            cur.execute("SELECT ma_nv FROM quality_employees WHERE qc_role = 'QC' AND don_vi = 'XNDT' LIMIT 1")
            row = cur.fetchone()
            if not row:
                self.skipTest('Chưa có QC XNDT trong DB')
            cur.execute("SELECT id FROM dm_ma_loi LIMIT 1")
            self.ma_loi = cur.fetchone()[0]
            cur.execute("""INSERT INTO prod_plan (id, ke_hoach, don_vi, bo_phan, is_active, mono,
                           source_system, source_record_id)
                           VALUES (%s, 'POS TEST', 'XNDT', '[]', TRUE, 'PL-POS-TEST', 'flat_line_sheet', 'XNDT:POS')""",
                        (PLAN,))
        self.client = TestClient(main.app)
        self.addCleanup(self.client.close)
        self.client.cookies.set('ma_nv', main.encode_ma_nv_cookie(row[0]))

    def flat_slots(self, *qtys):
        slots = [{'slot': i + 1, 'qty': q, 'cumulative': None} for i, q in enumerate(qtys)]
        with self.conn.cursor() as cur:
            cur.execute("""INSERT INTO qc_flat_output (don_vi, source_record_id, report_date, qty, slots)
                           VALUES ('XNDT', 'XNDT:POS', %s, NULL, %s::jsonb)""", (DAY, json.dumps(slots)))

    def failed(self, hhmm, n=1, rework=False):
        """n SP lỗi lúc hhmm: +1 Lỗi (qc_output_sp_log) + phiếu lỗi cùng mã lỗi."""
        with self.conn.cursor() as cur:
            cur.execute("""INSERT INTO qc_error_log_sp (plan_id, date, station, output, defect_count, created_at)
                           VALUES (%s, %s, %s, 0, %s, %s) RETURNING id""", (PLAN, DAY, STATION, n, at(hhmm)))
            log_id = cur.fetchone()[0]
            for i in range(n):
                cur.execute("""INSERT INTO qc_output_sp_log (plan_id, date, station, delta, status, created_at)
                               VALUES (%s, %s, %s, 1, 'Failed', %s)""", (PLAN, DAY, STATION, at(hhmm)))
                cur.execute("""INSERT INTO qc_defect (error_log_sp_id, sp_index, ma_loi_id, rework_done, created_at)
                               VALUES (%s, %s, %s, %s, %s)""", (log_id, i + 1, self.ma_loi, rework, at(hhmm)))

    def summary(self):
        r = self.client.get('/api/qc/input/pos-summary', params={'plan_id': PLAN, 'date': DAY, 'station': STATION})
        self.assertEqual(r.status_code, 200, r.text)
        data = r.json()
        data['by'] = {b['time_bucket']: b for b in data['buckets']}
        return data

    @staticmethod
    def mass(bucket):
        return [i for i in bucket['items'] if i['loai_loi'] == 'Lỗi đại trà']

    # --- Chuyền bệt (Sheet 2h) ---
    def test_flat_uses_sheet_slot_and_waits_for_missing_slot(self):
        self.flat_slots(100, None, None, None, None)
        self.failed('08:00', n=3)
        self.failed('08:30', n=1, rework=True)   # đã sửa → đã nằm trong số đạt Sheet
        self.failed('10:00', n=2)                # mốc 11h30 chưa có số Sheet
        data = self.summary()
        self.assertEqual(data['output_source'], 'sheet')
        b1, b2 = data['by'][B1], data['by'][B2]
        self.assertEqual((b1['output_total'], b1['defect_total'], b1['output_pending']), (103, 4, False))
        self.assertEqual(b1['defect_rate'], round(4 / 103 * 100, 2))
        self.assertEqual((b2['output_total'], b2['defect_rate'], b2['output_pending'], b2['defect_total']),
                         (None, None, True, 2))
        # 2 lỗi cùng mã ở mốc chưa có số → chưa xét "đại trà" (trước đây 2/2 = 100%).
        self.assertEqual(self.mass(b2), [])

    def test_flat_mass_defect_uses_sheet_denominator(self):
        self.flat_slots(10, 200, None, None, None)
        self.failed('08:00', n=2)    # 2/(10+2) ≥ 15% → đại trà
        self.failed('10:00', n=2)    # 2/(200+2) < 15% → không
        data = self.summary()
        self.assertEqual(len(self.mass(data['by'][B1])), 1)
        self.assertEqual(self.mass(data['by'][B2]), [])

    def test_flat_without_sheet_row_is_pending(self):
        self.failed('08:00')
        data = self.summary()
        self.assertTrue(all(b['output_pending'] for b in data['buckets']))

    # --- Chuyền treo (MES) ---
    def make_hanging(self):
        with self.conn.cursor() as cur:
            cur.execute("UPDATE prod_plan SET source_system = %s, source_record_id = NULL WHERE id = %s",
                        (main.HL_SOURCE_SYSTEM, PLAN))

    def test_hanging_uses_mes_slots(self):
        self.make_hanging()
        self.failed('08:00', n=1)
        live = {'qty': 715, 'slots': [150, 200, 0, 0, 0], 'fetched_at': 0}
        with patch.object(hanging_output_live, 'get_live_output', return_value=live) as get:
            data = self.summary()
        get.assert_called_once_with('XNDT', 'PL-POS-TEST', DAY)
        self.assertEqual(data['output_source'], 'mes')
        self.assertEqual(data['by'][B1]['output_total'], 151)
        self.assertEqual(data['by'][B2]['output_total'], 200)
        self.assertEqual((data['by'][B3]['output_total'], data['by'][B3]['output_pending']), (0, False))

    def test_hanging_unreachable_or_old_app_is_pending(self):
        self.make_hanging()
        cases = ((hanging_output_live.LiveOutputError('x'), 'Không lấy được số MES theo mốc'),
                 ({'qty': 5, 'slots': None}, 'App chuyền treo chưa hỗ trợ số theo mốc'),
                 (None, 'Đơn vị chưa cấu hình kéo số MES'))
        for result, note in cases:
            kw = {'side_effect': result} if isinstance(result, Exception) else {'return_value': result}
            with patch.object(hanging_output_live, 'get_live_output', **kw):
                data = self.summary()
            self.assertEqual(data['output_note'], note)
            self.assertTrue(all(b['output_pending'] for b in data['buckets']))

    # --- Kế hoạch nhập tay: không đổi ---
    def test_manual_plan_keeps_qc_counts(self):
        with self.conn.cursor() as cur:
            cur.execute("UPDATE prod_plan SET source_system = NULL WHERE id = %s", (PLAN,))
            for _ in range(9):
                cur.execute("""INSERT INTO qc_output_sp_log (plan_id, date, station, delta, status, created_at)
                               VALUES (%s, %s, %s, 1, 'Passed', %s)""", (PLAN, DAY, STATION, at('08:00')))
        self.failed('08:00')
        with patch.object(hanging_output_live, 'get_live_output') as get:
            data = self.summary()
        get.assert_not_called()
        self.assertEqual(data['output_source'], 'qc')
        self.assertEqual((data['by'][B1]['output_total'], data['by'][B1]['defect_total']), (10, 1))
        self.assertEqual(data['by'][B2]['output_total'], 0)

    def test_live_payload_slots_parsing(self):
        parse = hanging_output_live._parse_slots
        self.assertEqual(parse([{'slot': i, 'qty': i * 10} for i in range(5, 0, -1)]), [10, 20, 30, 40, 50])
        self.assertIsNone(parse(None))
        self.assertIsNone(parse([{'slot': 1, 'qty': 1}]))
        self.assertIsNone(parse([{'slot': 1, 'qty': 'x'}] * 5))


if __name__ == '__main__':
    unittest.main()
