// Dùng chung cho trang điểm danh học sinh và giáo viên.
document.addEventListener('DOMContentLoaded', function () {
    var form = document.querySelector('form[data-attendance]');
    var filterForm = document.querySelector('form[data-attendance-filter]');
    var isStudent = !!form && form.dataset.attendance === 'student';
    var leaving = false;   // đã đồng ý rời trang hoặc đang lưu

    function byId(id) { return document.getElementById(id); }

    // ----- Theo dõi thay đổi chưa lưu -------------------------------------
    function trackedInputs() {
        if (!form) { return []; }
        return Array.from(form.querySelectorAll('input[type="checkbox"]')).filter(function (i) {
            return i.id !== 'allowOffSchedule';
        });
    }
    // So với defaultChecked (trạng thái server gửi về), không cộng dồn số lần chạm
    function isDirty(input) { return !input.disabled && input.checked !== input.defaultChecked; }
    function dirtyInputs() { return trackedInputs().filter(isDirty); }

    // ----- Bản nháp: iOS có thể tắt app ngầm bất cứ lúc nào ----------------
    var draftKey = form ? 'attendance-draft:' + form.dataset.draftKey : null;

    function readDraft() {
        try { return JSON.parse(localStorage.getItem(draftKey)) || {}; } catch (e) { return {}; }
    }
    function writeDraft() {
        if (!form) { return; }
        var draft = {};
        dirtyInputs().forEach(function (i) { draft[i.id] = i.checked; });
        try {
            if (Object.keys(draft).length) { localStorage.setItem(draftKey, JSON.stringify(draft)); }
            else { localStorage.removeItem(draftKey); }
        } catch (e) { /* chế độ riêng tư */ }
    }
    function clearDraft() {
        try { localStorage.removeItem(draftKey); } catch (e) { /* bỏ qua */ }
    }
    function restoreDraft() {
        var draft = readDraft();
        var ids = Object.keys(draft);
        var toggle = byId('allowOffSchedule');
        var needsOffSchedule = ids.some(function (id) {
            var input = byId(id);
            return input && input.disabled && input.dataset.offSchedule && draft[id];
        });
        if (toggle && needsOffSchedule) {
            toggle.checked = true;
            toggle.dispatchEvent(new Event('change', { bubbles: true }));
        }
        ids.forEach(function (id) {
            var input = byId(id);
            if (input && !input.disabled) { input.checked = draft[id]; }
        });
        var notice = byId('draftNotice');
        if (notice) { notice.hidden = dirtyInputs().length === 0; }
    }

    // ----- Cập nhật giao diện ---------------------------------------------
    function setText(id, value) {
        var el = byId(id);
        if (el) { el.textContent = value; }
    }

    function refresh() {
        if (!form) { return; }
        var inputs = trackedInputs();
        inputs.forEach(function (i) {
            var box = i.closest('.att-row, .ta-chip');
            if (!box) { return; }
            box.classList.toggle('is-on', i.checked);
            box.classList.toggle('is-dirty', isDirty(i));
        });

        var changes = dirtyInputs().length;
        var status = byId('saveStatus');
        status.textContent = changes ? changes + ' thay đổi chưa lưu' : status.dataset.idle;
        status.classList.toggle('is-dirty', changes > 0);

        if (!isStudent) { return; }
        setText('saveCount', 'Có mặt ' + inputs.filter(function (i) { return i.checked; }).length + '/' + inputs.length);

        // Huy hiệu của admin: cộng chênh lệch vào số server tính, vì danh sách có thể đang bị lọc
        var stats = byId('slotStats');
        if (!stats) { return; }
        var present = Number(stats.dataset.present);
        var makeup = Number(stats.dataset.makeup);
        dirtyInputs().forEach(function (i) {
            var delta = i.checked ? 1 : -1;
            present += delta;
            if (i.closest('.att-row').dataset.scheduled === '0') { makeup += delta; }
        });
        setText('statPresent', present + (makeup ? ' (Đi bù ' + makeup + ')' : ''));
        setText('statAbsent', Math.max(0, Number(stats.dataset.registered) - (present - makeup)));
    }

    // ----- Rời trang khi chưa lưu -----------------------------------------
    function confirmLeave() {
        var n = leaving ? 0 : dirtyInputs().length;
        if (n && !window.confirm('Còn ' + n + ' thay đổi chưa lưu. Rời trang và bỏ các thay đổi này?')) {
            return false;
        }
        if (n) { clearDraft(); }
        leaving = true;
        return true;
    }

    document.addEventListener('click', function (e) {
        var link = e.target.closest('a[href]');
        if (!link || e.defaultPrevented || e.ctrlKey || e.metaKey || e.shiftKey) { return; }
        if (link.target === '_blank' || link.getAttribute('href').charAt(0) === '#') { return; }
        if (!confirmLeave()) { e.preventDefault(); }
    });
    window.addEventListener('beforeunload', function (e) {
        if (!leaving && dirtyInputs().length) { e.preventDefault(); e.returnValue = ''; }
    });
    // Quay lại bằng nút/vuốt Back: trang lấy từ bộ nhớ đệm nên phải mở khoá lại
    window.addEventListener('pageshow', function (e) {
        if (!e.persisted) { return; }
        leaving = false;
        setSaving(false);
        refresh();
    });

    document.querySelectorAll('form').forEach(function (f) {
        if (f === form) { return; }
        f.addEventListener('submit', function (e) {
            if (!confirmLeave()) { e.preventDefault(); }
        });
    });

    // ----- Bộ lọc ngày / ca ------------------------------------------------
    var dateInput = byId('date');
    var slotSelect = byId('slot');

    // form.submit() không bắn sự kiện submit nên phải tự hỏi trước
    function loadList() {
        if (!dateInput.value) { dateInput.value = dateInput.defaultValue; }
        if (!confirmLeave()) { return false; }
        filterForm.submit();
        return true;
    }

    if (dateInput && dateInput.hasAttribute('data-autoload')) {
        dateInput.addEventListener('change', function () {
            if (!dateInput.value || !loadList()) { dateInput.value = dateInput.defaultValue; }
        });
    }

    // Ca có data-day-only chỉ mở đúng thứ đó: 2 = Thứ Hai ... 7 = Thứ Bảy (trùng Schedule.day_of_week)
    function scheduleDayOf(value) {
        var p = (value || '').split('-');
        if (p.length !== 3) { return null; }
        var jsDay = new Date(Number(p[0]), Number(p[1]) - 1, Number(p[2])).getDay();
        return jsDay >= 1 ? jsDay + 1 : null;
    }

    if (dateInput && slotSelect) {
        var chips = Array.from(document.querySelectorAll('.slot-chip'));
        var syncSlots = function () {
            var day = String(scheduleDayOf(dateInput.value));
            if (dateInput.value) {
                setText('dateWeekday', day === 'null' ? 'CN, ' : 'T' + day + ', ');
                setText('dateText', dateInput.value.split('-').reverse().join('/'));
            }
            Array.from(slotSelect.options).forEach(function (opt) {
                var dayOnly = opt.getAttribute('data-day-only');
                if (!dayOnly) { return; }
                var open = day === dayOnly;
                opt.hidden = opt.disabled = !open;
                opt.style.display = open ? '' : 'none';
                if (!open && opt.selected) { slotSelect.value = ''; }
            });
            chips.forEach(function (chip) {
                var dayOnly = chip.dataset.dayOnly;
                chip.hidden = !!dayOnly && day !== dayOnly;
                var active = chip.dataset.slot === slotSelect.value;
                chip.classList.toggle('is-active', active);
                chip.setAttribute('aria-pressed', active);
            });
        };
        var loadButton = filterForm.querySelector('.att-f-submit');
        var onPhone = function () { return loadButton.offsetParent === null; };
        // Người dùng chọn ở lại (còn thay đổi chưa lưu) thì trả bộ lọc về như lúc tải trang
        var loadOrRevert = function () {
            if (!loadList()) { filterForm.reset(); }
            syncSlots();
        };
        dateInput.addEventListener('change', syncSlots);
        dateInput.addEventListener('input', syncSlots);
        slotSelect.addEventListener('change', syncSlots);
        chips.forEach(function (chip) {
            chip.addEventListener('click', function () {
                slotSelect.value = chip.dataset.slot;
                loadOrRevert();
            });
        });
        // Điện thoại không có nút "Tải danh sách": đổi ngày hoặc giáo viên là tải luôn
        [dateInput, byId('recorded_by_filter')].forEach(function (input) {
            input.addEventListener('change', function () {
                if (onPhone() && dateInput.value && slotSelect.value) { loadOrRevert(); }
            });
        });
        syncSlots();
    }

    // ----- Lưu --------------------------------------------------------------
    var saveButton = byId('saveButton');
    var saveLabel = saveButton ? saveButton.innerHTML : '';
    var SCROLL_KEY = 'attendance-scroll';

    function setSaving(saving) {
        if (!saveButton) { return; }
        saveButton.disabled = saving;
        saveButton.innerHTML = saving
            ? '<span class="spinner-border spinner-border-sm me-2" aria-hidden="true"></span>Đang lưu…'
            : saveLabel;
    }

    if (form) {
        form.addEventListener('submit', function () {
            if (isStudent) {
                var boxes = trackedInputs();
                var idOf = function (i) { return i.dataset.studentId; };
                byId('present_student_ids').value = boxes.filter(function (i) { return i.checked && !i.disabled; }).map(idOf).join(',');
                byId('visible_student_ids').value = boxes.map(idOf).join(',');
            }
            writeDraft();      // mất mạng hoặc hết phiên thì mở lại vẫn còn
            leaving = true;
            try { sessionStorage.setItem(SCROLL_KEY, location.href + '|' + window.scrollY); } catch (e) { /* bỏ qua */ }
            setSaving(true);
        });

        document.addEventListener('change', function (e) {
            if (!form.contains(e.target) || e.target.type !== 'checkbox') { return; }
            refresh();
            writeDraft();
        });

        var discard = byId('draftDiscard');
        if (discard) {
            discard.addEventListener('click', function () {
                trackedInputs().forEach(function (i) { if (!i.disabled) { i.checked = i.defaultChecked; } });
                clearDraft();
                byId('draftNotice').hidden = true;
                refresh();
            });
        }

        restoreDraft();
        writeDraft();          // bỏ các mục đã khớp với server
        refresh();

        // Giữ nguyên chỗ đang xem sau khi lưu
        try {
            var saved = sessionStorage.getItem(SCROLL_KEY) || '';
            sessionStorage.removeItem(SCROLL_KEY);
            var cut = saved.lastIndexOf('|');
            if (cut > 0 && saved.slice(0, cut) === location.href) { window.scrollTo({ top: Number(saved.slice(cut + 1)), behavior: 'instant' }); }
        } catch (e) { /* bỏ qua */ }
    }

    // Thông báo "đã lưu" tự ẩn trên điện thoại (nơi nó nổi trên danh sách)
    var flash = document.querySelector('.app-flash .alert-success');
    if (flash && getComputedStyle(flash.parentNode).position === 'fixed') {
        setTimeout(function () { flash.remove(); }, 3000);
    }

    if (!isStudent) { return; }

    // ----- Lọc nhanh theo tên (chỉ ẩn bằng CSS, vẫn gửi đủ khi lưu) ---------
    function plain(text) {
        return text.normalize('NFD').replace(/[\u0300-\u036f]/g, '').replace(/đ/gi, 'd').toLowerCase();
    }
    var list = byId('student-attendance-list');
    var nameFilter = byId('nameFilter');
    function applyNameFilter() {
        var q = plain(nameFilter.value.trim());
        list.querySelectorAll('.att-row').forEach(function (row) {
            row.classList.toggle('is-filtered', plain(row.dataset.name).indexOf(q) === -1);
        });
    }
    nameFilter.addEventListener('input', applyNameFilter);
    nameFilter.addEventListener('keydown', function (e) {
        if (e.key === 'Enter') { e.preventDefault(); nameFilter.blur(); }
    });

    // ----- Học sinh học bù (API lưu ngay) -----------------------------------
    var searchInput = byId('makeup_search');
    var results = byId('makeup_results');
    var slotInfo = { date: form.elements.date.value, time_slot: form.elements.time_slot.value };

    function el(tag, className, text) {
        var node = document.createElement(tag);
        if (className) { node.className = className; }
        if (text !== undefined) { node.textContent = text; }
        return node;
    }
    function showMessage(text, className) { results.replaceChildren(el('p', className + ' small mt-2 mb-0', text)); }

    function appendRow(student) {
        var empty = byId('emptyRow');
        if (empty) { empty.remove(); }
        var row = byId('attRowTemplate').content.firstElementChild.cloneNode(true);
        var box = row.querySelector('.attendance-checkbox');
        var label = row.querySelector('label');
        row.dataset.name = student.name;
        row.querySelector('.att-stt').textContent = list.querySelectorAll('.att-row').length + 1;
        row.querySelector('.js-name').textContent = student.name;
        row.querySelector('.att-grade').textContent = student.grade;
        row.querySelector('.js-label').textContent = student.name + ' có mặt';
        box.id = label.htmlFor = 'present_' + student.id;
        box.dataset.studentId = student.id;
        list.appendChild(row);

        var stats = byId('slotStats');
        if (stats) {
            stats.dataset.present = Number(stats.dataset.present) + 1;
            stats.dataset.makeup = Number(stats.dataset.makeup) + 1;
        }
        applyNameFilter();
        refresh();
    }

    function addStudent(student, button) {
        button.disabled = true;
        fetch('/api/add_makeup_student', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ student_id: student.id, date: slotInfo.date, time_slot: slotInfo.time_slot })
        }).then(function (r) { return r.json(); }).then(function (data) {
            if (!data.ok) {
                button.disabled = false;
                alert(data.msg || 'Không thể thêm học sinh.');
                return;
            }
            appendRow(data.student);
            button.replaceWith(el('span', 'badge bg-success', 'Đã thêm'));
        }).catch(function () {
            button.disabled = false;
            alert('Lỗi kết nối, chưa thêm được học sinh.');
        });
    }

    function doSearch() {
        var q = searchInput.value.trim();
        if (!q) { return; }
        showMessage('Đang tìm…', 'text-muted');
        fetch('/api/search_students?' + new URLSearchParams({ q: q, date: slotInfo.date, time_slot: slotInfo.time_slot }))
            .then(function (r) { return r.json(); })
            .then(function (students) {
                if (!students.length) { showMessage('Không tìm thấy học sinh nào.', 'text-muted'); return; }
                var ul = el('ul', 'makeup-list');
                students.forEach(function (s) {
                    var li = el('li', 'makeup-item');
                    var info = el('div');
                    info.append(el('div', 'fw-semibold', s.name), el('div', 'text-muted small', s.grade));
                    li.append(info);
                    if (s.already_added) {
                        li.append(el('span', 'badge bg-success', 'Đã có trong ca'));
                    } else {
                        var button = el('button', 'btn btn-primary btn-sm', 'Thêm');
                        button.type = 'button';
                        button.addEventListener('click', function () { addStudent(s, button); });
                        li.append(button);
                    }
                    ul.append(li);
                });
                results.replaceChildren(ul);
            })
            .catch(function () { showMessage('Lỗi tìm kiếm. Kiểm tra mạng hoặc đăng nhập lại.', 'text-danger'); });
    }

    byId('btn_makeup_search').addEventListener('click', doSearch);
    searchInput.addEventListener('keydown', function (e) {
        if (e.key === 'Enter') { e.preventDefault(); doSearch(); }
    });
});
