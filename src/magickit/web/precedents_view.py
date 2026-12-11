"""裁量の判例の承認画面 ``/dashboard/precedents`` — B-4 (人の扉)。

thread: spirrow-magickit ``T-human-work-labels-and-discretion-precedents``
(Bohr 設計 v1 B-4 msg-2312、v2 B-3 改 msg-2314、B2 の指示 msg-2554、
Einstein の go msg-2555)。

- **扉は web だけ。** 承認・修正して承認・却下・撤回・promoted への変更は
  この画面の POST だけが受ける。どの MCP にも承認の tool は無い (裁定 2、
  ``tests/unit/test_discretion_precedents.py::test_no_approval_tool_on_any_instance``)。
- **誰が操作できるか** は ``identity.is_approver(request,
  settings.precedents_approver_logins)``。Deploy の ``deploy_approver_logins``
  とは別のキーで、既定は空。空なら画面は読み取り専用で、POST は 403 で
  何も書かない
  (``tests/unit/test_precedents_view.py::test_post_refused_when_allowlist_empty``)。
- 別サイトからの POST は、許可リストに載った人の identity が付いていても
  拒否する (Deploy と同じ ``identity.cross_site``)。
- 操作はすべて B1 の :func:`magickit.web.precedents.transition` を
  ``expected_rev`` 付きで呼ぶ。上限・遷移・rev の検査はそこ (store の
  ``BEGIN IMMEDIATE``) にあり、この画面では重複して持たない。
- ``approved_by`` は tailnet のログイン名、``approved_via`` は
  ``dashboard_tailnet``。フォームから名前は受けない。

画面に出すもの: 候補の全文 (原則・当たる条件・当たらない条件・範囲・
出どころ)、前の版との差分、根拠の msg へのリンクと引用 (承認する人が目で
確かめるため、v2 B-3 改)。
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, Response

from magickit.config import get_settings
from magickit.core import discretion_precedents as dp
from magickit.utils.logging import get_logger
from magickit.web import decisions as decisions_module
from magickit.web import identity
from magickit.web import precedents as precedents_module
from magickit.web.deps import templates

logger = get_logger(__name__)

router = APIRouter()

#: ``approved_via`` の値 (設計 v1 B-4)。
APPROVED_VIA = "dashboard_tailnet"

_NO_STORE = "no-store"

#: 画面の操作 → 移る先の状態。``edit_approve`` だけが本文を受ける。
ACTIONS: dict[str, str] = {
    "approve": dp.STATUS_ACTIVE,
    "edit_approve": dp.STATUS_ACTIVE,
    "reject": dp.STATUS_REJECTED,
    "withdraw": dp.STATUS_WITHDRAWN,
    "promote": dp.STATUS_PROMOTED,
}

ERR_ACTION = "action_invalid"
ERR_CROSS_SITE = "cross_site"
ERR_NOT_APPROVER = "not_approver"
ERR_EXPECTED_REV = "expected_rev_invalid"

_MESSAGES: dict[str, str] = {
    **precedents_module.ERROR_MESSAGES,
    ERR_ACTION: "その操作はありません。",
    ERR_CROSS_SITE: "別サイトからの操作として拒否しました。",
    ERR_NOT_APPROVER: "この経路では判例を操作できません。",
    ERR_EXPECTED_REV: "操作する版 (rev) が分かりません。画面を読み直してください。",
}

#: 状態の表示。
STATUS_LABEL = {
    dp.STATUS_CANDIDATE: "候補",
    dp.STATUS_ACTIVE: "有効",
    dp.STATUS_WITHDRAWN: "撤回",
    dp.STATUS_REJECTED: "却下",
    dp.STATUS_PROMOTED: "条文の note に昇格",
}

#: 差分を出す項目 (本文の 5 項目と範囲)。
DIFF_FIELDS = (*dp.CONTENT_FIELDS, "projects")


def _lines(text: str) -> list[str]:
    """改行区切りの入力を項目のリストにする (空の行は捨てる)。"""
    return [line.strip() for line in (text or "").splitlines() if line.strip()]


def diff_against_previous_version(
    row: dict[str, Any], history: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """current の行と、比較の基準にした行との差分。

    差分は項目ごとに ``{field, before, after}``。基準は次の順に決める:

    1. 一つ前の版 (version - 1) があれば、その最後の行。``projects`` を含む
       すべての項目をこの行と比べる (同じ版の中での projects の変更も、
       前の版との差分の中に出る)。
    2. 前の版が無く (version 1)、同じ版に current より前の行があれば、その版の
       最初の行。``projects`` は version を増やさない (設計 v2 B-1/B-2 改) ので、
       version 1 のままの projects の変更はここで出る。
    3. どちらも無ければ空。

    Pinned by ``tests/unit/test_precedents_view.py::test_diff_against_previous_version``
    (1 と 3) and
    ``tests/unit/test_precedents_view.py::test_diff_version_one_projects_change`` (2).
    """
    same = [h for h in history if h["precedent_id"] == row["precedent_id"]]
    prev = [h for h in same if h["version"] == row["version"] - 1]
    base = prev[-1] if prev else None
    if base is None:
        first_of_version = [h for h in same if h["version"] == row["version"]]
        if first_of_version and first_of_version[0]["rev"] != row["rev"]:
            base = first_of_version[0]
    if base is None:
        return []
    return [
        {"field": name, "before": base[name], "after": row[name]}
        for name in DIFF_FIELDS
        if base[name] != row[name]
    ]


def _view_row(row: dict[str, Any], history: list[dict[str, Any]]) -> dict[str, Any]:
    basis_url = None
    if row.get("basis_project") and row.get("basis_thread_id"):
        basis_url = decisions_module._thread_page_url(
            row["basis_project"], row["basis_thread_id"]
        )
        if row.get("basis_msg_id"):
            basis_url += f"#{row['basis_msg_id']}"
    status = row["status"]
    return {
        **row,
        "status_label": STATUS_LABEL.get(status, status),
        "basis_url": basis_url,
        "diff": diff_against_previous_version(row, history),
        "actions": sorted(
            a for a, to in ACTIONS.items() if to in dp.TRANSITIONS.get(status, frozenset())
            and not (a == "approve" and status == dp.STATUS_ACTIVE)
        ),
    }


async def _context(
    request: Request, *, flash: str | None = None, flash_ok: bool = False
) -> dict[str, Any]:
    settings = get_settings()
    allowed = settings.precedents_approver_logins
    store = precedents_module._get_store()
    ctx: dict[str, Any] = {
        "active_page": "precedents",
        "can_approve": identity.is_approver(request, allowed),
        "viewer_login": identity.tailnet_login(request),
        "approvers_configured": bool(allowed),
        "max_active": precedents_module._max_active(),
        "flash": flash,
        "flash_ok": flash_ok,
        "kinds": sorted(dp.KIND_VALUES),
        "narrows_by_kind": {k: sorted(v) for k, v in dp.NARROWS_BY_KIND.items()},
        "unavailable": False,
    }
    try:
        current = await store.list_rows()
        history = await store.list_rows(history=True)
    except Exception as e:  # noqa: BLE001
        logger.warning("precedents page: store raised", error=str(e))
        ctx.update({"unavailable": True, "candidates": [], "active": [], "closed": []})
        return ctx
    rows = [_view_row(r, history) for r in current]
    ctx["candidates"] = [r for r in rows if r["status"] == dp.STATUS_CANDIDATE]
    ctx["active"] = [r for r in rows if r["status"] == dp.STATUS_ACTIVE]
    ctx["closed"] = [
        r for r in rows if r["status"] not in (dp.STATUS_CANDIDATE, dp.STATUS_ACTIVE)
    ]
    ctx["active_count"] = len(ctx["active"])
    return ctx


async def _render(
    request: Request,
    *,
    flash: str | None = None,
    flash_ok: bool = False,
    status_code: int = 200,
) -> HTMLResponse:
    ctx = await _context(request, flash=flash, flash_ok=flash_ok)
    if ctx["unavailable"] and status_code == 200:
        status_code = 503
    return templates.TemplateResponse(
        request,
        "precedents.html",
        ctx,
        status_code=status_code,
        headers={"Cache-Control": _NO_STORE},
    )


@router.get("/dashboard/precedents", response_class=HTMLResponse)
async def precedents_page(request: Request, saved: str = "") -> HTMLResponse:
    """候補・有効・終わった判例の一覧 (B-4)。許可リストに無い人には操作を出さない。"""
    return await _render(
        request,
        flash="保存しました。" if saved == "1" else None,
        flash_ok=saved == "1",
    )


@router.post("/dashboard/precedents/{precedent_id}/{action}", response_class=HTMLResponse)
async def precedents_action(
    request: Request,
    precedent_id: str,
    action: str,
    expected_rev: Annotated[str, Form()] = "",
    kind: Annotated[str, Form()] = "",
    narrows: Annotated[str, Form()] = "",
    principle: Annotated[str, Form()] = "",
    applies_when: Annotated[str, Form()] = "",
    does_not_apply_when: Annotated[str, Form()] = "",
    projects: Annotated[str, Form()] = "",
) -> Response:
    """判例の状態を移す (B-4)。扉の検査 → 入力の検査 → ``transition``。

    扉の検査で落ちたら 403 で何も書かない
    (``tests/unit/test_precedents_view.py::test_post_refused_for_login_not_on_list``)。
    ``expected_rev`` が古ければ 409 で最新の版を出し直す
    (``tests/unit/test_precedents_view.py::test_stale_expected_rev_is_refused``)。
    上限は store が判定する
    (``tests/unit/test_precedents_view.py::test_approval_at_limit_refused_via_web``)。
    """
    login = identity.tailnet_login(request)
    if identity.cross_site(request):
        logger.warning(
            "Precedent action refused: cross-site POST",
            precedent_id=precedent_id, action=action, login=login,
        )
        return await _render(request, flash=_MESSAGES[ERR_CROSS_SITE], status_code=403)
    if not identity.is_approver(request, get_settings().precedents_approver_logins):
        logger.warning(
            "Precedent action refused: not an approver",
            precedent_id=precedent_id, action=action, login=login,
        )
        why = (
            f"tailnet identity = {login} は判例の承認者リストにありません。"
            if login
            else "tailnet identity が付いていません (:8443 の tailscale serve 経由で開いてください)。"
        )
        return await _render(request, flash=_MESSAGES[ERR_NOT_APPROVER] + why, status_code=403)
    to_status = ACTIONS.get(action)
    if to_status is None:
        return await _render(request, flash=_MESSAGES[ERR_ACTION], status_code=400)
    try:
        rev = int(expected_rev.strip())
    except ValueError:
        return await _render(request, flash=_MESSAGES[ERR_EXPECTED_REV], status_code=400)
    content: dp.Content | None = None
    if action == "edit_approve":
        content, error = dp.validate_content(
            kind=kind,
            narrows=narrows,
            principle=principle,
            applies_when=_lines(applies_when),
            does_not_apply_when=_lines(does_not_apply_when),
            projects=_lines(projects.replace(",", "\n")),
        )
        if error is not None or content is None:
            return await _render(
                request, flash=_MESSAGES.get(error or "", error), status_code=400
            )
    result = await precedents_module.transition(
        precedent_id=precedent_id,
        expected_rev=rev,
        to_status=to_status,
        approver=login or "unknown",
        approved_via=APPROVED_VIA,
        content=content,
    )
    if not result.get("ok"):
        error = result.get("error_type") or ""
        status_code = 409 if error in (dp.ERR_REV_CONFLICT, dp.ERR_LIMIT, dp.ERR_TRANSITION) else 400
        if error == dp.ERR_NOT_FOUND:
            status_code = 404
        return await _render(
            request, flash=str(result.get("message") or error), status_code=status_code
        )
    logger.info(
        "Precedent transitioned from dashboard",
        precedent_id=precedent_id, action=action, approved_by=login,
        rev=result["row"]["rev"],
    )
    return Response(
        status_code=303,
        headers={"Location": "/dashboard/precedents?saved=1", "Cache-Control": _NO_STORE},
    )


__all__ = ["router", "ACTIONS", "APPROVED_VIA", "diff_against_previous_version"]
