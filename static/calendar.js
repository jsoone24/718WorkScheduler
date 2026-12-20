document.addEventListener('click', async event => {
    const cell = event.target.closest('.cell-btn[data-post]');
    if (!cell || cell.disabled) return;
    const message = document.getElementById('calendar-message');
    cell.disabled = true;
    try {
        const response = await fetch(cell.dataset.post, {
            method: 'POST',
            body: new URLSearchParams(JSON.parse(cell.dataset.vals))
        });
        if (!response.ok) {
            message.textContent = (await response.json()).detail;
            return;
        }
        const html = await response.text();
        const next = new DOMParser().parseFromString(html, 'text/html').querySelector('button.cell-btn');
        if (!next) throw new Error('Missing cell');
        cell.replaceWith(next);
        next.focus({preventScroll: true});
        message.textContent = '저장했습니다. 이미 편성된 날짜는 근무표에서 다시 편성하세요.';
    } catch {
        message.textContent = '저장 여부를 확인하지 못했습니다. 새로고침 후 확인하세요.';
    } finally {
        cell.disabled = false;
    }
});
