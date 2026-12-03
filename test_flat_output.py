import unittest
from unittest.mock import Mock
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from flat_output import validate, register


class FlatOutputTests(unittest.TestCase):
    def data(self):
        return dict(don_vi='XN2',outputs=[dict(source_record_id='XN2:mother',date='2026-09-12',qty=80,
            slots=[dict(slot=i+1,qty=v,cumulative=c) for i,(v,c) in enumerate([(100,100),(-20,80),(None,None),(None,None),(None,None)])])])

    def test_corrections_and_missing_slots(self):
        self.assertEqual(validate(self.data())[1][0]['qty'],80)

    def test_cross_unit_duplicate_and_bad_totals_rejected(self):
        for change in ('unit','duplicate','total'):
            p=self.data()
            if change=='unit': p['outputs'][0]['source_record_id']='XN3:mother'
            if change=='duplicate': p['outputs']*=2
            if change=='total': p['outputs'][0]['qty']=900
            with self.assertRaises(HTTPException): validate(p)

    def test_auth_rejected_before_database(self):
        app=FastAPI()
        connect=Mock()
        register(app,connect,'test-key')
        response=TestClient(app).post('/api/qc/flat-output/push',json=self.data())
        self.assertEqual(response.status_code,403)
        connect.assert_not_called()

class FlatOutputEndpointTests(unittest.TestCase):
    """Trang nhập liệu QC gọi /api/qc/hanging-output cho kế hoạch chuyền bệt (DB thật, rollback)."""

    def setUp(self):
        import psycopg2
        from unittest.mock import patch
        import main
        from test_qc_roles import TransactionConnection
        self.conn = psycopg2.connect(main.DATABASE_URL)
        self.addCleanup(self.conn.close)
        self.addCleanup(self.conn.rollback)
        p = patch.object(main, 'get_db_connection', return_value=TransactionConnection(self.conn))
        p.start()
        self.addCleanup(p.stop)
        with self.conn.cursor() as cur:
            cur.execute("SELECT ma_nv FROM quality_employees WHERE qc_role='QC' AND don_vi='XNDT' LIMIT 1")
            row = cur.fetchone()
            if not row:
                self.skipTest('Chưa có QC XNDT trong DB')
            cur.execute("""INSERT INTO prod_plan (id, ke_hoach, don_vi, bo_phan, is_active, source_system, source_record_id)
                           VALUES (-930001, 'FLAT TEST', 'XNDT', '[]', TRUE, 'flat_line_sheet', 'XNDT:FLAT-TEST')""")
            cur.execute("""INSERT INTO qc_flat_output (don_vi, source_record_id, report_date, qty, slots)
                           VALUES ('XNDT', 'XNDT:FLAT-TEST', '2026-11-30', 120, '[]')""")
            cur.execute("""INSERT INTO qc_error_log_sp (plan_id, date, station, output, defect_count)
                           VALUES (-930001, '2026-11-30', 'QC kiểm thành phẩm', 0, 2) RETURNING id""")
            log_id = cur.fetchone()[0]
            cur.execute("INSERT INTO qc_defect (error_log_sp_id, sp_index, rework_done) VALUES (%s, 1, TRUE), (%s, 2, FALSE)",
                        (log_id, log_id))
        self.client = TestClient(main.app)
        self.addCleanup(self.client.close)
        self.client.cookies.set('ma_nv', main.encode_ma_nv_cookie(row[0]))

    def test_flat_plan_output_counts_reworked(self):
        r = self.client.get('/api/qc/hanging-output', params={'plan_id': -930001, 'date': '2026-11-30'})
        self.assertEqual(r.status_code, 200, r.text)
        d = r.json()
        self.assertEqual((d['qty'], d['defects'], d['reworked'], d['available']), (120.0, 2, 1, True))
        self.assertEqual(d['rate'], round(2 / 121 * 100, 1))
    def picker_ids(self, day, picker=True):
        params = {'don_vi': 'XNDT', 'only_active': 'true', 'report_date': day}
        if picker:
            params['picker'] = 'true'
        r = self.client.get('/api/prod-plan', params=params)
        self.assertEqual(r.status_code, 200, r.text)
        return {row['id'] for row in r.json()['rows']}

    def test_picker_hides_future_and_stale_flat_plans(self):
        with self.conn.cursor() as cur:
            for pid, rc, src in ((-930002, '2026-12-05', 'XNDT:FUTURE'),   # rải chuyền tương lai
                                 (-930003, '2026-10-01', 'XNDT:STALE'),    # cũ, không có sản lượng gần đây
                                 (-930004, '2026-10-01', 'XNDT:RUNNING'),  # cũ nhưng còn sản lượng
                                 (-930005, '2026-11-27', 'XNDT:NEW')):     # mới rải, chưa có sản lượng
                cur.execute("""INSERT INTO prod_plan (id, ke_hoach, don_vi, bo_phan, is_active, ngay_rc,
                               source_system, source_record_id)
                               VALUES (%s, 'PICKER', 'XNDT', '[]', TRUE, %s, 'flat_line_sheet', %s)""", (pid, rc, src))
            cur.execute("""INSERT INTO qc_flat_output (don_vi, source_record_id, report_date, qty, slots) VALUES
                           ('XNDT', 'XNDT:STALE', '2026-11-10', 5, '[]'),
                           ('XNDT', 'XNDT:RUNNING', '2026-11-28', 50, '[]')""")
            cur.execute("UPDATE prod_plan SET ngay_rc = '2026-10-01' WHERE id = -930001")
        mine = {-930001, -930002, -930003, -930004, -930005}
        self.assertEqual(self.picker_ids('2026-11-30') & mine, {-930001, -930004, -930005})
        # Ngày báo cáo sau ngày rải chuyền → kế hoạch tương lai hiện ra
        self.assertIn(-930002, self.picker_ids('2026-12-05'))
        # Xem lại ngày cũ: kế hoạch có sản lượng ngày đó vẫn chọn được
        self.assertIn(-930003, self.picker_ids('2026-11-12'))
        # Không truyền picker → giữ nguyên hành vi cũ
        self.assertEqual(self.picker_ids('2026-11-30', picker=False) & mine, mine)
        # Trang /qc: flat_picker_visible khớp đúng danh sách chọn của QC (cùng quy tắc)
        for day in ('2026-11-30', '2026-12-05', '2026-11-12'):
            r = self.client.get('/api/prod-plan', params={'don_vi': 'XNDT', 'only_active': 'true', 'report_date': day})
            rows = {row['id']: row for row in r.json()['rows'] if row['id'] in mine}
            self.assertEqual({i for i, row in rows.items() if row['flat_picker_visible']},
                             self.picker_ids(day) & mine, day)
        self.assertEqual(rows[-930003]['flat_last_output'], '2026-11-10')
        self.assertIsNone(rows[-930005]['flat_last_output'])

    def test_picker_bad_date_rejected(self):
        r = self.client.get('/api/prod-plan', params={'picker': 'true', 'report_date': '30/11/2026'})
        self.assertEqual(r.status_code, 422)


if __name__=='__main__': unittest.main()
