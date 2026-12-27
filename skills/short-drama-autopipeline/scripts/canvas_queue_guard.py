#!/usr/bin/env python3
"""画布 GPU 队列并发水位守护与紧凑状态摘要脚本。

将动辄 100KB–500KB 的 `canvas_get_state` / `generation_get_status` 落盘 JSON
压缩为 <1KB 的调度决策摘要，避免 Agent 反复整读大 JSON 消耗上下文，并按
镜头时长加权核算远端 GPU 槽位，防止超并发引发 30 分钟排队超时雪崩。

用法:
  python3 canvas_queue_guard.py --state canvas_state.json [--status gen_status.json] \
      [--project-state state.json] [--config config.json] [--json]
"""
import argparse
import json
import math
import os
import sys

DEFAULT_LIMITS = {
    "video_concurrency": 3,
    "image_concurrency": 4,
    "long_shot_seconds": 10,
    "long_shot_weight": 1.5,
    "ref2va_weight": 2.0,
    "max_ref_images_high_quality": 3,
}


def load_json(path: str):
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def load_limits(config_path: str) -> dict:
    limits = dict(DEFAULT_LIMITS)
    candidates = [config_path] if config_path else [
        os.path.join(os.getcwd(), "config.json"),
        os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "config.json"),
    ]
    for p in candidates:
        if p and os.path.isfile(p):
            cfg = load_json(p)
            for k, v in (cfg.get("limits") or {}).items():
                limits[k] = v
            break
    if config_path and not os.path.isfile(config_path):
        raise SystemExit(f"错误：指定的配置文件不存在：{config_path}")
    return limits


def video_slot_weight(md: dict, limits: dict) -> float:
    """按视频时长与模式估算远端 GPU 槽位权重。"""
    mode = str(md.get("videoMode") or md.get("mode") or "").lower()
    sec_raw = md.get("seconds") or md.get("duration") or 5
    try:
        sec = float(sec_raw)
    except (TypeError, ValueError):
        sec = 5.0

    weight = 1.0
    if sec >= float(limits.get("long_shot_seconds", 10)):
        weight = max(weight, float(limits.get("long_shot_weight", 1.5)))
    elif sec >= 8:
        weight = max(weight, 1.25)

    if mode == "reference":
        weight = max(weight, float(limits.get("ref2va_weight", 2.0)))
    return weight


def _is_video_config(node: dict) -> bool:
    md = node.get("metadata") or {}
    model = str(md.get("model") or "").lower()
    ntype = str(node.get("type") or "").lower()
    if "video" in ntype or "h3" in model or "minimax" in model or "kling" in model or "seedance" in model:
        return True
    return bool(md.get("videoMode") or md.get("vquality") or md.get("seconds"))


def _is_image_config(node: dict) -> bool:
    if _is_video_config(node):
        return False
    md = node.get("metadata") or {}
    model = str(md.get("model") or "").lower()
    ntype = str(node.get("type") or "").lower()
    return "image" in ntype or "qwen" in model or "moss" in model or "flux" in model


def _known_bytes(project_state: dict) -> set:
    known = set()
    if not project_state:
        return known
    for shot in project_state.get("shots") or []:
        for k in ("first_frame_node", "video_node"):
            nid = shot.get(k)
            bkey = "first_frame_bytes" if k == "first_frame_node" else "video_bytes"
            if nid and (shot.get(bkey) or 0) > 0:
                known.add(nid)
    for group in (project_state.get("assets") or {}).values():
        if isinstance(group, dict):
            for item in group.values():
                if isinstance(item, dict) and item.get("node_id") and (item.get("bytes") or 0) > 0:
                    known.add(item["node_id"])
    return known


def analyze_canvas(state: dict, status_data=None, project_state=None, limits=None) -> dict:
    limits = dict(DEFAULT_LIMITS, **(limits or {}))
    nodes = state.get("nodes") or []
    known_done = _known_bytes(project_state)

    active_statuses = {"running", "loading", "queued", "pending", "processing"}
    failed_statuses = {"failed", "error", "timeout"}

    running_videos = []
    running_images = []
    idle_configs = []
    failed_nodes = []
    newly_completed = []
    risk_warnings = []

    video_slot_used = 0.0
    image_slot_used = 0
    max_active_sec = 0.0

    for node in nodes:
        nid = node.get("id") or ""
        ntype = str(node.get("type") or "").lower()
        title = (node.get("title") or nid).splitlines()[0][:48]
        md = node.get("metadata") or {}
        st = str(node.get("status") or md.get("status") or "").lower()

        # 检查已落盘节点（以 bytes > 0 为唯一判真标准）
        if ntype == "video":
            b = int(md.get("bytes") or 0)
            if b > 0:
                if nid not in known_done:
                    newly_completed.append({"id": nid, "kind": "video", "title": title, "bytes": b})
                continue
        elif ntype == "image":
            imgs = md.get("images") or []
            max_b = max((int(im.get("bytes") or 0) for im in imgs), default=0)
            if max_b > 0:
                if nid not in known_done:
                    newly_completed.append({"id": nid, "kind": "image", "title": title, "bytes": max_b})
                continue

        # 活跃与异常节点统计
        if st in active_statuses:
            if ntype == "video" or _is_video_config(node):
                w = video_slot_weight(md, limits)
                video_slot_used += w
                try:
                    max_active_sec = max(max_active_sec, float(md.get("seconds") or 5))
                except (TypeError, ValueError):
                    pass
                running_videos.append({"id": nid, "title": title, "status": st, "weight": w})
            elif ntype == "image" or _is_image_config(node):
                image_slot_used += 1
                running_images.append({"id": nid, "title": title, "status": st})
        elif st == "idle" and ("config" in ntype or md.get("model")):
            idle_configs.append({"id": nid, "title": title, "kind": "video" if _is_video_config(node) else "image"})
        elif st in failed_statuses:
            err = str(md.get("error") or md.get("errorMessage") or "")[:80]
            failed_nodes.append({"id": nid, "title": title, "status": st, "error": err})

        # 配置级算力风险静态审计
        if "config" in ntype or md.get("model"):
            model = str(md.get("model") or "").lower()
            refs = md.get("references") or []
            quality = str(md.get("quality") or "").lower()
            vquality = str(md.get("vquality") or "")
            vmode = str(md.get("videoMode") or "").lower()
            vpreset = str(md.get("videoPreset") or "").lower()
            sec = md.get("seconds")

            if "qwen" in model and len(refs) > int(limits["max_ref_images_high_quality"]) and quality == "high":
                risk_warnings.append(
                    f"{nid}({title}): qwen 多参考({len(refs)}张)+quality=high 易触发上游显存/超时，建议改 <=3 参考或 medium"
                )
            if vquality == "1080":
                risk_warnings.append(
                    f"{nid}({title}): vquality=1080 实测仅 768p(+12.6%像素)，建议改用 720 降低算力与混剪缩放开销"
                )
            if isinstance(sec, (int, float)) and sec >= 15:
                risk_warnings.append(
                    f"{nid}({title}): seconds={sec} 在 17k+5 网格下溢出 15s 上限，请改 <=14"
                )
            if vmode == "reference" and vpreset == "action":
                risk_warnings.append(
                    f"{nid}({title}): Ref2VA 搭配 videoPreset=action 存在静默卡死风险，建议切回 default"
                )

    # 合并可选的 generation_get_status 结果（补全未写入节点 metadata 的 queued/running）
    status_summary = {}
    if isinstance(status_data, dict):
        status_summary = status_data.get("summary") or {}
        if status_summary:
            active_from_status = int(status_summary.get("running", 0)) + int(status_summary.get("queued", 0))
            if active_from_status > len(running_videos) + len(running_images):
                # 保守扣减未分类任务，防止低估远端队列负载
                extra = active_from_status - (len(running_videos) + len(running_images))
                video_slot_used += extra

    max_v = float(limits.get("video_concurrency", 3))
    max_i = int(limits.get("image_concurrency", 4))
    rem_v = max(0.0, round(max_v - video_slot_used, 2))
    safe_short_videos = int(math.floor(rem_v))
    long_w = float(limits.get("long_shot_weight", 1.5))
    safe_long_videos = int(math.floor(rem_v / long_w)) if long_w > 0 else 0
    safe_images = max(0, max_i - image_slot_used)

    # 自适应轮询间隔建议（减少无效 canvas_get_state 高频轮询）
    if running_videos:
        poll_sec = 240 if max_active_sec >= 10 else 150
    elif running_images:
        poll_sec = 45
    else:
        poll_sec = 0

    return {
        "total_nodes": len(nodes),
        "video_queue": {
            "active_count": len(running_videos),
            "weighted_slots_used": round(video_slot_used, 2),
            "max_slots": max_v,
            "safe_to_submit_short": safe_short_videos,
            "safe_to_submit_long": safe_long_videos,
            "active_ids": [v["id"] for v in running_videos],
        },
        "image_queue": {
            "active_count": len(running_images),
            "max_slots": max_i,
            "safe_to_submit": safe_images,
            "active_ids": [im["id"] for im in running_images],
        },
        "idle_configs": idle_configs,
        "failed_nodes": failed_nodes,
        "newly_completed": newly_completed,
        "risk_warnings": risk_warnings,
        "recommended_poll_sec": poll_sec,
        "status_summary": status_summary,
    }


def format_report(res: dict) -> str:
    vq = res["video_queue"]
    iq = res["image_queue"]
    lines = [
        f"Nodes: {res['total_nodes']} | "
        f"Video: {vq['active_count']} active ({vq['weighted_slots_used']}/{vq['max_slots']} weighted slots, "
        f"submit<= {vq['safe_to_submit_short']} short / {vq['safe_to_submit_long']} long) | "
        f"Image: {iq['active_count']}/{iq['max_slots']} (submit<= {iq['safe_to_submit']})",
        f"Completed(new): {len(res['newly_completed'])} | Idle: {len(res['idle_configs'])} | "
        f"Failed: {len(res['failed_nodes'])} | Next poll: {res['recommended_poll_sec']}s",
    ]
    if res["newly_completed"]:
        ids = ", ".join(f"{x['id']}({x['kind']},{x['bytes']}B)" for x in res["newly_completed"][:8])
        lines.append(f"  [NEW DONE] {ids}")
    if res["idle_configs"]:
        ids = ", ".join(f"{x['id']}({x['kind']})" for x in res["idle_configs"][:8])
        lines.append(f"  [IDLE RETRIGGER] {ids}")
    if res["failed_nodes"]:
        ids = ", ".join(f"{x['id']}:{x['error'] or x['status']}" for x in res["failed_nodes"][:8])
        lines.append(f"  [FAILED CLEANUP] {ids}")
    for w in res["risk_warnings"]:
        lines.append(f"  [RISK] {w}")
    return "\n".join(lines)


def main():
    ap = argparse.ArgumentParser(description="画布 GPU 队列并发水位守护与紧凑摘要工具")
    ap.add_argument("--state", required=True, help="canvas_get_state 落盘 JSON 路径")
    ap.add_argument("--status", default="", help="可选 generation_get_status 落盘 JSON 路径")
    ap.add_argument("--project-state", default="", help="可选项目 state.json（过滤已收片节点）")
    ap.add_argument("--config", default="", help="可选 config.json 路径")
    ap.add_argument("--max-video-slots", type=float, default=0.0, help="覆盖视频最大加权并发槽位")
    ap.add_argument("--max-image-slots", type=int, default=0, help="覆盖生图最大并发槽位")
    ap.add_argument("--json", action="store_true", help="输出紧凑 JSON")
    ap.add_argument("--strict", action="store_true", help="存在高风险配置或超并发时返回退出码 1")
    args = ap.parse_args()

    state = load_json(args.state)
    status_data = load_json(args.status) if args.status else None
    project_state = load_json(args.project_state) if args.project_state and os.path.isfile(args.project_state) else None
    limits = load_limits(args.config)
    if args.max_video_slots > 0:
        limits["video_concurrency"] = args.max_video_slots
    if args.max_image_slots > 0:
        limits["image_concurrency"] = args.max_image_slots

    res = analyze_canvas(state, status_data=status_data, project_state=project_state, limits=limits)
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(format_report(res))

    if args.strict and (
        res["risk_warnings"]
        or res["video_queue"]["weighted_slots_used"] > res["video_queue"]["max_slots"]
    ):
        sys.exit(1)


if __name__ == "__main__":
    main()
