// Chạy như app trên điện thoại: menu dưới đáy, hướng dẫn cài đặt và ghi nhớ đăng nhập.
document.addEventListener('DOMContentLoaded', function () {
    // Chạm ra ngoài thì đóng menu (nút Menu tự bật/tắt qua Bootstrap)
    var nav = document.getElementById('navbarNav');
    document.addEventListener('click', function (e) {
        if (!nav.classList.contains('show') || nav.contains(e.target)) { return; }
        if (e.target.closest('[data-bs-target="#navbarNav"]')) { return; }
        bootstrap.Collapse.getOrCreateInstance(nav, { toggle: false }).hide();
    });

    var ua = navigator.userAgent;
    // iPad đời mới tự nhận là Macintosh nhưng có cảm ứng
    var isIOS = /iPhone|iPad|iPod/.test(ua) || (/Macintosh/.test(ua) && navigator.maxTouchPoints > 1);
    var standalone = navigator.standalone === true || window.matchMedia('(display-mode: standalone)').matches;
    var DISMISS_KEY = 'install-hint-dismissed';

    if (standalone) {
        // App ở màn hình chính có thể mất cookie phiên khi đóng, nên mặc định ghi nhớ đăng nhập
        var remember = document.getElementById('remember');
        if (remember) { remember.checked = true; }
        return;
    }

    document.querySelectorAll('.js-install-item').forEach(function (el) { el.hidden = false; });
    document.querySelectorAll(isIOS ? '.js-install-ios' : '.js-install-other').forEach(function (el) { el.hidden = false; });

    var hint = document.getElementById('installHint');
    if (!hint || !isIOS) { return; }
    var dismissed = null;
    try { dismissed = localStorage.getItem(DISMISS_KEY); } catch (e) { /* chế độ riêng tư */ }
    if (dismissed) { return; }
    hint.hidden = false;
    hint.querySelector('.js-install-dismiss').addEventListener('click', function () {
        hint.hidden = true;
        try { localStorage.setItem(DISMISS_KEY, '1'); } catch (e) { /* bỏ qua */ }
    });
});
