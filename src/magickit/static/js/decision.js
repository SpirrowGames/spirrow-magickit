/* 判断フォームの「次の担当」を、選んだ選択肢に合わせて切り替える。
 *
 * 判断ページ (/dashboard/decisions/{p}/{t}) と、やることの右ペインの両方で
 * 読む。右ペインは HTMX で差し替わる ∴ リスナは document に 1 組だけ張る。
 *
 * - 選択肢の radio は data-next (その選択肢を選んだら次に動く人の推定、
 *   無ければ空) を持つ。select は data-fallback (推定が無いときの既定) を持つ。
 * - 人が select を触ったら data-touched を立て、以後は切り替えない
 *   (手で選んだ値を黙って上書きしない)。
 * - select に無い値にはしない (Prismind 未登録の名前など)。
 *
 * JS が無くても、サーバが描いた初期値のまま送れる (上乗せ)。
 */
(function () {
    "use strict";

    function selectOf(form) {
        return form.querySelector("select[name='next_participant']");
    }

    function hasOption(select, value) {
        for (var i = 0; i < select.options.length; i++) {
            if (select.options[i].value === value) return true;
        }
        return false;
    }

    document.addEventListener("change", function (e) {
        var el = e.target;
        if (!el || !el.closest) return;
        var form = el.closest("form[data-next-follow]");
        if (!form) return;
        var select = selectOf(form);
        if (!select) return;

        if (el === select) {
            select.setAttribute("data-touched", "1");
            return;
        }
        if (el.name !== "content" || el.type !== "radio" || !el.checked) return;
        if (select.getAttribute("data-touched")) return;

        // 推定も既定も無ければ空 (「宛先を送らない」) に戻す。前の選択肢の
        // 宛先を残すと、選んだ選択肢と違う人に送ってしまう。
        var next = el.getAttribute("data-next") || select.getAttribute("data-fallback") || "";
        if (hasOption(select, next)) select.value = next;
    });
})();
