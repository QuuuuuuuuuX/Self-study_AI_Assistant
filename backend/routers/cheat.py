"""速查表路由：应用内可编辑的四段速查页 + 一键导出 PDF。

同一份内容两条出口：页面上能随时改（发现老忘的点就加一行），
PDF 是打印/塞手机用的终点。所以 PDF 每次都按当前库里的内容重新生成，
不做缓存 —— 改完导出必须是最新的。

生成要跑十几批模型调用（一门大课几百个术语），HTTP 同步等会超时，
所以改成「起任务 + 轮询进度」：前端能看到第 3/14 批，也知道还剩多久。
"""
import threading

from fastapi import APIRouter, HTTPException, Response

from .. import core, pdfexport, store
from ..deps import course_or_404

router = APIRouter()

# 每门课一份生成任务状态。故意放内存：重启后任务本来就没了，
# 落库反而会留下「永远 running」的假状态。
CHEAT_JOBS: dict[str, dict] = {}


@router.get("/api/courses/{cid}/cheat")
def api_cheat_get(cid: str):
    course_or_404(cid)
    data = store.cheat_list(cid)
    data["sections"] = list(store.CHEAT_SECTIONS)
    job = CHEAT_JOBS.get(cid)
    data["job"] = job if (job and job.get("running")) else None
    return data


@router.get("/api/courses/{cid}/cheat/status")
def api_cheat_status(cid: str):
    course_or_404(cid)
    return CHEAT_JOBS.get(cid) or {"running": False, "done": 0, "total": 0,
                                   "added": 0, "error": ""}


@router.post("/api/courses/{cid}/cheat/generate")
def api_cheat_generate(cid: str, body: dict):
    """按勾选的资料重生成整份速查表（会覆盖现有内容，前端先确认过）。"""
    course_or_404(cid)
    ids = [str(x) for x in (body.get("material_ids") or []) if x]
    if not ids:
        raise HTTPException(400, "请先选择资料")
    if not core.load_config().get("api_key"):
        raise HTTPException(400, "还没配置 API Key")

    job = CHEAT_JOBS.get(cid)
    if job and job.get("running"):
        return {"started": False, "status": job}

    # 先算批数：前端立刻能显示「0/14」，不用干等第一次模型返回
    batches, _ = core.cheat_batches(ids)
    if not batches:
        raise HTTPException(400, "所选资料还没有解析成功的正文")

    st = {"running": True, "done": 0, "total": len(batches), "added": 0, "error": ""}
    CHEAT_JOBS[cid] = st

    def run():
        try:
            def progress(done, total):
                st["done"], st["total"] = int(done), int(total)

            items = core.generate_cheat(cid, ids, progress=progress)
            st["added"] = store.cheat_replace(cid, items)
        except Exception as e:          # noqa: BLE001  错误要留给前端看
            st["error"] = str(e)[:200]
        finally:
            st["running"] = False

    threading.Thread(target=run, daemon=True).start()
    return {"started": True, "status": st}


@router.post("/api/courses/{cid}/cheat/items")
def api_cheat_add(cid: str, body: dict):
    course_or_404(cid)
    return store.cheat_add_item(
        cid,
        section=str(body.get("section") or "terms"),
        title=str(body.get("title") or ""),
        body=str(body.get("body") or ""),
        material_id=str(body.get("material_id") or ""),
        page=int(body.get("page") or 0),
    )


@router.patch("/api/cheat/items/{iid}")
def api_cheat_update(iid: int, body: dict):
    fields = {k: v for k, v in body.items() if k in store.CHEAT_FIELDS}
    if not fields:
        raise HTTPException(400, "没有可更新的字段")
    try:
        ok = store.cheat_update_item(iid, **fields)
    except ValueError as e:
        raise HTTPException(400, str(e))
    if not ok:
        raise HTTPException(404, "条目不存在")
    return {"ok": True}


@router.delete("/api/cheat/items/{iid}")
def api_cheat_delete(iid: int):
    if not store.cheat_delete_item(iid):
        raise HTTPException(404, "条目不存在")
    return {"ok": True}


@router.get("/api/courses/{cid}/cheat.pdf")
def api_cheat_pdf(cid: str):
    co = course_or_404(cid)
    data = store.cheat_list(cid)
    if not data["items"]:
        raise HTTPException(400, "速查表还是空的")
    pdf = pdfexport.build_cheat_pdf(co.get("code") or "", co.get("name") or "", data["items"])
    name = f"{pdfexport.safe_filename(co.get('code') or 'cheat')}-cheatsheet.pdf"
    return Response(
        content=pdf,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{name}"'},
    )
