"""FastAPI 应用：门店维表迟到时的销售明细预读额度演练。

启动（本地）：
    python scripts/generate_data.py
    uvicorn app.main:app --host 0.0.0.0 --port 8000
启动（Compose）：
    docker compose up --build
然后打开 http://localhost:8000/docs ，在 POST /api/query 里填 region=华东、
preload_quota=3 执行即可。
"""
from __future__ import annotations

from dataclasses import asdict

from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse, RedirectResponse

from . import dim as dim_mod
from . import sales as sales_mod
from .config import API_HOST, API_PORT, DATA_DIR, DIM_SHARDS
from .faults import fault_registry
from .models import (
    DefaultDetailDelayUpdate,
    DetailFaultUpdate,
    QueryErrorResponse,
    QueryRequest,
    QueryResponse,
    ShardFaultUpdate,
)
from .orchestrator import QueryFailed, QueryOrchestrator
from .scenarios import SCENARIO_DESCRIPTIONS, apply_scenario

app = FastAPI(
    title="门店维表迟到 · 销售明细预读额度演练",
    version="1.1.0",
    description=(
        "门店维表拆成两片、每店一份销售明细。在 **POST /api/query** 填写地区与预读额度：\n\n"
        "- 维表未齐时，预读循环按额度尝试打开尚未确认入选的明细，发起一次扣 1 额度，失败也扣；\n"
        "- 维表确认不入选的门店不再发起读取；每店只读取/汇总一次；\n"
        "- 任一分片或入选明细失败 -> 整次查询 502；未入选坏文件不影响结果。\n\n"
        "**增量汇总（跨查询）**：门店补录流水只追加单行 CSV，财务重查时同一份明细只读"
        "尚未汇总的字节（首次/换档后全量）；末尾行写出换行符后才计入；更正由上游整份"
        "原子替换，换档后即使同名等长也重算；每份明细本次实读字节数见响应 "
        "`detail_reads[].bytes_read` 与 `total_bytes_read`；缓存状态见 "
        "`GET /control/cache`，可用 `POST /control/cache/reset` 清空。\n\n"
        "可用 `/control/*` 独立设置两片维表或任一明细的延迟/故障，或直接套用场景预设。"
    ),
)


@app.get("/", include_in_schema=False)
async def root() -> RedirectResponse:
    return RedirectResponse(url="/docs")


@app.get("/health", tags=["运维"], summary="健康检查")
async def health() -> dict[str, object]:
    return {
        "status": "ok",
        "data_dir": str(DATA_DIR),
        "dim_shards": {str(i): str(p) for i, p in DIM_SHARDS.items()},
        "detail_store_ids": sales_mod.list_detail_store_ids(),
    }


@app.get("/api/catalog", tags=["查询演练"], summary="查看维表两片内容与明细文件清单")
async def catalog() -> dict[str, object]:
    shards: dict[str, object] = {}
    for shard_id in (0, 1):
        try:
            rows = dim_mod.read_dim_rows(shard_id)
            error = None
        except FileNotFoundError:
            rows, error = [], f"分片文件不存在: {DIM_SHARDS[shard_id]}"
        shards[str(shard_id)] = {
            "file": str(DIM_SHARDS[shard_id]),
            "stores": rows,
            "error": error,
        }
    return {
        "data_dir": str(DATA_DIR),
        "dim_shards": shards,
        "sales_files": [str(sales_mod.detail_path(sid))
                        for sid in sales_mod.list_detail_store_ids()],
        "faults": fault_registry.snapshot(sales_mod.list_detail_store_ids()),
        "scenarios": SCENARIO_DESCRIPTIONS,
    }


@app.post(
    "/api/query",
    tags=["查询演练"],
    summary="按地区筛选门店并按预读额度执行一次查询演练",
    response_model=QueryResponse,
    responses={
        502: {"model": QueryErrorResponse,
              "description": "任一片维表或任一入选门店明细读取失败，整次查询报错（含审计）"},
        422: {"description": "参数校验失败（地区为空、额度超出 0..100）"},
    },
    response_description="入选门店销售额、实际读取的明细文件与全链路耗时/审计",
)
async def run_query(req: QueryRequest) -> JSONResponse:
    orchestrator = QueryOrchestrator(
        region=req.region.strip(),
        quota=req.preload_quota,
        registry=fault_registry,
    )
    try:
        result = await orchestrator.run()
    except QueryFailed as failed:
        return JSONResponse(status_code=502, content=failed.body.model_dump())
    return JSONResponse(status_code=200, content=result.model_dump())


# ---------------------------------------------------------------- 故障注入控制
@app.get("/control/faults", tags=["故障注入"], summary="查看当前全部延迟/故障配置")
async def get_faults() -> dict[str, object]:
    return fault_registry.snapshot(sales_mod.list_detail_store_ids())


@app.put("/control/shards/{shard_id}", tags=["故障注入"],
         summary="独立设置某一片维表的读取延迟或故障")
async def update_shard_fault(shard_id: int, body: ShardFaultUpdate) -> dict[str, object]:
    if shard_id not in (0, 1):
        raise HTTPException(status_code=404, detail=f"维表分片只有 0 和 1，收到 {shard_id}")
    fault = fault_registry.set_shard(shard_id, body.delay_ms, body.fail)
    return {"shard_id": shard_id, "fault": asdict(fault),
            "faults": fault_registry.snapshot(sales_mod.list_detail_store_ids())}


@app.put("/control/details/{store_id}", tags=["故障注入"],
         summary="设置某一家门店明细文件的读取延迟或故障")
async def update_detail_fault(store_id: str, body: DetailFaultUpdate) -> dict[str, object]:
    if store_id not in sales_mod.list_detail_store_ids():
        raise HTTPException(
            status_code=404,
            detail=f"没有门店 {store_id} 的明细文件；可选：{sales_mod.list_detail_store_ids()}",
        )
    fault = fault_registry.set_detail(store_id, body.delay_ms, body.fail)
    return {"store_id": store_id, "fault": asdict(fault),
            "faults": fault_registry.snapshot(sales_mod.list_detail_store_ids())}


@app.put("/control/default-detail-delay", tags=["故障注入"],
         summary="设置未单独配置的明细文件的默认扫描延迟")
async def update_default_detail_delay(body: DefaultDetailDelayUpdate) -> dict[str, object]:
    fault_registry.set_default_detail_delay(body.delay_ms)
    return {"default_detail_delay_ms": body.delay_ms,
            "faults": fault_registry.snapshot(sales_mod.list_detail_store_ids())}


@app.post("/control/reset", tags=["故障注入"], summary="清空全部延迟与故障配置")
async def reset_faults() -> dict[str, object]:
    fault_registry.reset()
    return {"reset": True,
            "faults": fault_registry.snapshot(sales_mod.list_detail_store_ids())}


# ---------------------------------------------------------------- 增量汇总缓存
@app.get("/control/cache", tags=["增量汇总缓存"],
         summary="查看各明细文件的增量汇总缓存（版本/世代/已汇总偏移/累计值）")
async def get_incremental_cache() -> dict[str, object]:
    return {"entries": sales_mod.incremental_cache.snapshot()}


@app.post("/control/cache/reset", tags=["增量汇总缓存"],
          summary="清空增量汇总缓存（下次查询对各明细重新全量汇总）")
async def reset_incremental_cache() -> dict[str, object]:
    sales_mod.incremental_cache.reset()
    return {"reset": True, "entries": {}}


@app.post("/control/scenarios/{name}", tags=["故障注入"],
          summary="一键应用演练场景预设",
          description="可选：" + "；".join(f"`{k}`（{v}）" for k, v in SCENARIO_DESCRIPTIONS.items()))
async def apply_named_scenario(name: str) -> dict[str, object]:
    if name not in SCENARIO_DESCRIPTIONS:
        raise HTTPException(
            status_code=404,
            detail=f"未知场景 {name}，可选：{sorted(SCENARIO_DESCRIPTIONS)}",
        )
    info = apply_scenario(name, fault_registry)
    info["faults"] = fault_registry.snapshot(sales_mod.list_detail_store_ids())
    return info


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("app.main:app", host=API_HOST, port=API_PORT, reload=False)
