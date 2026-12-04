// Hỏi QC "lỗi lặp lại ở 3 chiếc liên tiếp?" lúc bấm Ghi nhận, khi 1 combo (bộ phận - chi tiết - mã lỗi)
// xuất hiện ở SP lỗi đang nhập và 2 SP lỗi ngay trước nó. App chỉ biết thứ tự SP lỗi,
// không biết giữa chúng có chiếc đạt hay không, nên QC xác nhận Có/Không; câu trả lời
// gửi kèm từng lỗi (lap_lai_3) → server ghi qc_defect_multi phục vụ CAP khi QC chọn Có.
// Script thường, nạp sau defect-form.js và trước submit-offline.js.

let recentSavedCache = null; // { key, products: [{ defects: [{ bo_phan_id, chi_tiet_id, ma_loi_id, lap_lai_3 }] }] }

function repeatCtxKey() {
    return [selectedPlanId, reportDateStr, getActiveStation() || ''].join('|');
}

// SP lỗi đã lưu gần nhất (server). Mất mạng → dùng bản nhớ tạm (gồm cả SP vừa lưu/xếp hàng chờ).
async function loadRecentSavedProducts() {
    const key = repeatCtxKey();
    if (!recentSavedCache || recentSavedCache.key !== key) recentSavedCache = { key, products: [] };
    const ctrl = new AbortController();
    const timer = setTimeout(() => ctrl.abort(), 2500);
    try {
        const qs = new URLSearchParams({ plan_id: selectedPlanId, date: reportDateStr, station: getActiveStation() || '', limit: 3 });
        const res = await fetch('/api/qc/error-log-sp/recent-combos?' + qs, { signal: ctrl.signal });
        if (res.ok) {
            const data = await res.json();
            if (recentSavedCache.key === key) recentSavedCache.products = data.products || [];
        }
    } catch (e) {
        // giữ bản nhớ tạm
    } finally {
        clearTimeout(timer);
    }
    return recentSavedCache.products;
}

// Gọi sau khi lưu / đưa vào hàng chờ: nhớ các SP vừa gửi để lần hỏi sau vẫn đúng khi mất mạng.
function rememberSubmittedProducts(defectProducts) {
    const key = repeatCtxKey();
    if (!recentSavedCache || recentSavedCache.key !== key) recentSavedCache = { key, products: [] };
    recentSavedCache.products = recentSavedCache.products.concat(defectProducts).slice(-3);
}

function repeatComboKey(bp, ct, ml) {
    return [bp, ct, ml].map(v => String(v ?? '')).join('|');
}

function selectedText(sel) {
    if (!sel || !sel.value) return '';
    const opt = Array.from(sel.options).find(o => o.value === sel.value);
    return opt ? opt.textContent.trim() : '';
}

// Combo của 1 dòng lỗi trên form; null nếu chưa chọn đủ bộ phận - chi tiết - mã lỗi.
function itemRepeatCombo(item) {
    const block = item.closest('.bo-phan-block');
    if (!block) return null;
    const bp = block.querySelector('.sel-bo-phan')?.value;
    const ct = block.querySelector('.sel-chi-tiet')?.value;
    const mlCombo = item.querySelector('.combo-dropdown[data-type="ma-loi"]');
    const mlVal = getSelectedComboValue(mlCombo, item.querySelector('.sel-ma-loi'));
    if (!bp || !ct || !mlVal) return null;
    const ml = mlVal.split('|')[0];
    return {
        key: repeatComboKey(parseInt(bp), parseInt(ct), parseInt(ml)),
        parts: {
            bo_phan: boPhanName(block, bp),
            chi_tiet: chiTietName(block),
            loi: (mlCombo?.querySelector('.combo-trigger')?.textContent || '').trim(),
        },
    };
}

// Chế độ chọn theo hình: select ẩn chỉ chứa id → lấy tên từ danh mục / vị trí đã chọn.
function boPhanName(block, bpId) {
    const bp = (masterBoPhan || []).find(b => String(b.id) === String(bpId));
    if (bp && bp.ten_bo_phan) return bp.ten_bo_phan;
    const card = block.querySelector('.vp-khoi-card.active .vp-khoi-name');
    return (card?.textContent || '').trim() || selectedText(block.querySelector('.sel-bo-phan'));
}
function chiTietName(block) {
    const vp = block.querySelector('.combo-dropdown[data-type="vp-chi-tiet"]');
    const vpText = vp ? getSelectedComboValue(vp, vp.querySelector('select')) && (vp.querySelector('.combo-trigger')?.textContent || '').trim() : '';
    return vpText || selectedText(block.querySelector('.sel-chi-tiet'));
}

// Danh sách combo của 1 SP: [{ key, yes }] (yes = đã xác nhận lặp 3).
function savedProductCombos(prod) {
    return (prod.defects || []).map(d => ({ key: repeatComboKey(d.bo_phan_id, d.chi_tiet_id, d.ma_loi_id), yes: !!d.lap_lai_3 }));
}
function formProductCombos(productEl) {
    return Array.from(productEl.querySelectorAll('.defect-item')).map(it => {
        const c = itemRepeatCombo(it);
        return c ? { key: c.key, yes: it.dataset.repeatKey === c.key && it.dataset.repeatAnswer === 'yes' } : null;
    }).filter(Boolean);
}

// Cần hỏi khi combo có ở cả 2 SP lỗi ngay trước, và chưa được xác nhận "Có" ở 2 SP đó
// (tránh hỏi lại chiếc thứ 4, 5 của cùng một chuỗi đã báo).
function needsRepeatQuestion(item, saved) {
    const combo = itemRepeatCombo(item);
    const productEl = item.closest('.defect-product');
    if (!combo || !productEl || productEl.dataset.existing === '1') return null;
    const formProducts = Array.from(document.querySelectorAll('.defect-product:not([data-existing="1"])'));
    const before = formProducts.slice(0, formProducts.indexOf(productEl));
    const prev = saved.map(savedProductCombos).concat(before.map(formProductCombos)).slice(-2);
    if (prev.length < 2) return null;
    const hits = prev.map(list => list.find(c => c.key === combo.key));
    if (hits.some(h => !h) || hits.some(h => h.yes)) return null;
    return combo;
}

let repeatQuestionChain = Promise.resolve();

// Hỏi (nếu cần) cho 1 dòng lỗi; lưu câu trả lời vào data-repeat-answer. Các lần hỏi xếp hàng tuần tự.
function checkRepeatForItem(item, saved = null) {
    repeatQuestionChain = repeatQuestionChain.then(async () => {
        if (!item.isConnected || !selectedPlanId) return;
        const combo = itemRepeatCombo(item);
        if (!combo) return;
        if (item.dataset.repeatKey === combo.key && item.dataset.repeatAnswer) return;
        const list = saved || await loadRecentSavedProducts();
        const ask = needsRepeatQuestion(item, list);
        item.dataset.repeatKey = combo.key;
        if (!ask) {
            item.dataset.repeatAnswer = 'skip';
            item.querySelector('.repeat-badge')?.remove();
            return;
        }
        const yes = await askRepeatQuestion(ask.parts);
        item.dataset.repeatAnswer = yes ? 'yes' : 'no';
        renderRepeatBadge(item);
    }).catch(e => console.error(e));
    return repeatQuestionChain;
}

// Trước khi lưu: đảm bảo mọi dòng lỗi mới đã được kiểm tra (theo thứ tự SP).
async function ensureRepeatAnswers() {
    const saved = await loadRecentSavedProducts();
    for (const productEl of document.querySelectorAll('.defect-product:not([data-existing="1"])')) {
        for (const item of productEl.querySelectorAll('.defect-item')) {
            // "không cần hỏi" có thể đã cũ (SP trước vừa sửa/xoá) → kiểm tra lại; Có/Không thì giữ.
            if (item.dataset.repeatAnswer === 'skip') delete item.dataset.repeatAnswer;
            await checkRepeatForItem(item, saved);
        }
    }
}

function itemRepeatFlag(item) {
    const combo = itemRepeatCombo(item);
    return !!combo && item.dataset.repeatKey === combo.key && item.dataset.repeatAnswer === 'yes';
}

function renderRepeatBadge(item) {
    let badge = item.querySelector('.repeat-badge');
    if (!badge) {
        badge = document.createElement('div');
        badge.className = 'repeat-badge';
        item.appendChild(badge);
    }
    const yes = item.dataset.repeatAnswer === 'yes';
    badge.className = `repeat-badge ${yes ? 'yes' : 'no'}`;
    badge.innerHTML = yes
        ? '<i class="fas fa-triangle-exclamation me-1"></i>Lỗi lặp lại 3 chiếc liên tiếp (ghi nhận CAP)'
        : '<i class="fas fa-check me-1"></i>Không phải lặp 3 chiếc liên tiếp';
}

function askRepeatQuestion(parts) {
    const row = (name, value) => value ? `<div><span>${name}</span><b>${esc(value)}</b></div>` : '';
    return new Promise(resolve => {
        const overlay = document.createElement('div');
        overlay.className = 'repeat-modal-overlay';
        overlay.innerHTML = `
            <div class="repeat-modal" role="dialog" aria-modal="true">
                <div class="repeat-modal-title"><i class="fas fa-triangle-exclamation me-2"></i>Lỗi lặp lại?</div>
                <div class="repeat-modal-combo">
                    ${row('Bộ phận', parts.bo_phan)}${row('Chi tiết', parts.chi_tiet)}${row('Lỗi', parts.loi)}
                </div>
                <div class="repeat-modal-text">Combo này đã có ở 2 sản phẩm lỗi ngay trước.<br><b>Có phải lỗi lặp lại ở 3 chiếc liên tiếp không?</b></div>
                <div class="repeat-modal-actions">
                    <button type="button" class="btn btn-outline-secondary" data-answer="no">Không</button>
                    <button type="button" class="btn btn-danger" data-answer="yes">Có</button>
                </div>
            </div>`;
        overlay.addEventListener('click', e => {
            const btn = e.target.closest('[data-answer]');
            if (!btn) return;
            overlay.remove();
            resolve(btn.dataset.answer === 'yes');
        });
        document.body.appendChild(overlay);
    });
}
