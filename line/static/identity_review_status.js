function startIdentityReviewStatus(readIdToken, subjectType) {
    const panel = document.getElementById("identity-review");
    const message = document.getElementById("identity-review-status");
    const retry = document.getElementById("identity-review-refresh");
    const messages = {
        none: "目前沒有這個身分的審核紀錄。",
        pending: "工會正在審核您的身分，請稍後回到這個頁面查詢。",
        approved: "工會已核准這次身分審核。",
        rejected: "這次身分審核未通過，請在 LINE 官方帳號聊天室留言聯絡工會。",
        cancelled: "這次身分審核已取消。",
        expired: "這次身分審核已逾期，請從 LINE 重新開啟身分綁定。",
    };

    function show(text) {
        panel.hidden = false;
        message.textContent = text;
    }

    async function refresh() {
        if (retry.disabled) return;
        retry.disabled = true;
        try {
            const token = readIdToken();
            if (!token) {
                show("請從 LINE 重新開啟此頁，再查詢審核結果。");
                return;
            }
            const response = await fetch("/api/v1/line/identity/review/status", {
                method: "POST",
                headers: {"Content-Type": "application/json", "Authorization": `Bearer ${token}`},
                body: JSON.stringify({subject_type: subjectType}),
            });
            if (response.status === 401) {
                show("請從 LINE 重新開啟此頁，再查詢審核結果。");
                return;
            }
            if (!response.ok) throw new Error("identity review unavailable");
            const {data} = await response.json();
            if (!Object.prototype.hasOwnProperty.call(messages, data?.status)) {
                throw new Error("invalid identity review status");
            }
            if (data.status === "none" && panel.hidden) return;
            show(messages[data.status]);
        } catch {
            show("暫時無法查詢工會審核結果，請稍後再試。");
        } finally {
            retry.disabled = false;
        }
    }

    retry.addEventListener("click", refresh);
    window.addEventListener("pageshow", event => {
        if (event.persisted) void refresh();
    });
    document.addEventListener("visibilitychange", () => {
        if (document.visibilityState === "visible") void refresh();
    });
    void refresh();
}
