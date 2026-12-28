#!/usr/bin/env python3
"""画布 GPU 队列并发水位守护与紧凑状态摘要脚本。

本脚本用于辅助解析并压缩 `canvas_get_state` 与实时 `generation_get_status` 的落盘 JSON，
**不替代实时状态查询**。通过 <1KB 摘要降低 Agent 上下文消耗，并基于可配置的经验权重估算
远端队列水位与提交前风险配置。

用法:
  python3 canvas_queue_guard.py --state canvas_state.json --status gen_status.json \
      [--project-state state.json] [--config config.json] [--json] [--strict]
"""
import argparse
import json
import math
import os
import sys

# 经验权重均为可配置估算值，可通过 config.json 的 limits 段覆盖
DEFAULT_LIMITS = {
    "video_concurrency": 3.0,
    "image_concurrency": 4,
    "short_shot_weight": 1.0,
    "medium_shot_seconds": 8,
    "medium_shot_weight": 1.25,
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


def video_slot_weight(md: dict, limits: dict) -> tuple:
    """按视频时长与模式返回 (档位名, 估算槽位权重)。"""
    mode = str(md.get("videoMode") or md.get("mode") or "").lower()
    sec_raw = md.get("seconds") or md.get("duration") or 5
    try:
        sec = float(sec_raw)
    except (TypeError, ValueError):
        sec = 5.0

    if mode == "reference":
        return "ref2va", float(limits.get("ref2va_weight", 2.0))
    if sec >= float(limits.get("long_shot_seconds", 10)):
        return "long", float(limits.get("long_shot_weight", 1.5))
    if sec >= float(limits.get("medium_shot_seconds", 8)):
        return "medium", float(limits.get("medium_shot_weight", 1.25))
    return "short", float(limits.get("short_shot_weight", 1.0))


def _is_video_node(node: dict) -> bool:
    md = node.get("metadata") or {}
    model = str(md.get("model") or "").lower()
    ntype = str(node.get("type") or "").lower()
    if "video" in ntype or "h3" in model or "minimax" in model or "kling" in model or "seedance" in model:
        return True
    return bool(md.get("videoMode") or md.get("vquality") or md.get("seconds"))


def _is_image_node(node: dict) -> bool:
    if _is_video_node(node):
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


def _task_candidate_keys(task: dict) -> list:
    """按优先级提取任务可能关联到的画布节点 ID 候选列表。"""
    keys = []
    for field in ("nodeId", "outputNodeId", "targetNodeId", "configNodeId", "id"):
        val = str(task.get(field) or "").strip()
        if val and val not in keys:
            keys.append(val)
    return keys


def _task_meta_dict(task: dict) -> dict:
    """合并 task 顶层与 task.metadata 中的有效字段。"""
    merged = {}
    if isinstance(task.get("metadata"), dict):
        merged.update(task["metadata"])
    for k in ("model", "seconds", "duration", "videoMode", "mode", "vquality", "videoPreset", "type", "kind"):
        if task.get(k) not in (None, ""):
            merged[k] = task[k]
    return merged


def _infer_task_kind(task: dict) -> str:
    md = _task_meta_dict(task)
    kind_hint = str(md.get("mode") or md.get("type") or md.get("kind") or "").lower()
    model_hint = str(md.get("model") or "").lower()
    if "video" in kind_hint or "h3" in model_hint or "minimax" in model_hint or md.get("videoMode") or md.get("seconds"):
        return "video"
    if "image" in kind_hint or "qwen" in model_hint or "moss" in model_hint:
        return "image"
    return "unknown"


def _merge_billing_meta(base_md: dict, extra_md: dict) -> tuple:
    """合并节点与实时任务元数据；若双方对同一关键计费字段（videoMode/seconds）存在冲突则返回冲突说明。"""
    merged = dict(base_md or {})
    conflicts = []

    b_mode = str(merged.get("videoMode") or merged.get("mode") or "").lower()
    e_mode = str(extra_md.get("videoMode") or extra_md.get("mode") or "").lower()
    if b_mode and e_mode and b_mode != e_mode:
        conflicts.append(f"videoMode冲突({b_mode} vs {e_mode})")
    elif e_mode and not b_mode:
        merged["videoMode"] = extra_md.get("videoMode") or extra_md.get("mode")

    b_sec = merged.get("seconds") or merged.get("duration")
    e_sec = extra_md.get("seconds") or extra_md.get("duration")
    if b_sec not in (None, "") and e_sec not in (None, ""):
        try:
            if abs(float(b_sec) - float(e_sec)) > 0.5:
                conflicts.append(f"seconds冲突({b_sec} vs {e_sec})")
        except (TypeError, ValueError):
            pass
    elif e_sec not in (None, "") and b_sec in (None, ""):
        merged["seconds"] = e_sec

    for k in ("model", "vquality", "videoPreset"):
        if extra_md.get(k) not in (None, "") and not merged.get(k):
            merged[k] = extra_md[k]
    return merged, conflicts


def analyze_canvas(state: dict, status_data=None, project_state=None, limits=None) -> dict:
    limits = dict(DEFAULT_LIMITS, **(limits or {}))
    nodes = state.get("nodes") or []
    node_map = {str(n.get("id") or ""): n for n in nodes if n.get("id")}
    known_done = _known_bytes(project_state)

    active_statuses = {"running", "loading", "queued", "pending", "processing"}
    failed_statuses = {"failed", "error", "timeout"}

    running_videos = {}  # canonical_id -> dict（按对齐后的规范 ID 去重并保存合并元数据）
    running_images = {}
    unknown_active = {}
    merge_conflicts = []
    idle_configs = []
    failed_nodes = []
    newly_completed = []
    risk_warnings = []

    max_active_sec = 0.0

    for node in nodes:
        nid = str(node.get("id") or "")
        ntype = str(node.get("type") or "").lower()
        title = (node.get("title") or nid).splitlines()[0][:48]
        md = node.get("metadata") or {}
        st = str(node.get("status") or md.get("status") or "").lower()

        # 已落盘节点（bytes > 0 为唯一判真标准）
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
            if ntype == "video" or _is_video_node(node):
                running_videos[nid] = {"id": nid, "title": title, "status": st, "meta": dict(md)}
            elif ntype == "image" or _is_image_node(node):
                running_images[nid] = {"id": nid, "title": title, "status": st, "meta": dict(md)}
            else:
                unknown_active[nid] = {"id": nid, "title": title, "status": st, "meta": dict(md)}
        elif st == "idle" and ("config" in ntype or md.get("model")):
            idle_configs.append({"id": nid, "title": title, "kind": "video" if _is_video_node(node) else "image"})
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

    # 合并实时 generation_get_status 结果：先按关联字段对齐节点与任务，再合并元数据后统一计费
    status_summary = {}
    unexplained_active_count = 0
    if isinstance(status_data, dict):
        status_summary = status_data.get("summary") or {}
        for task in status_data.get("tasks") or []:
            if not isinstance(task, dict):
                continue
            tst = str(task.get("status") or "").lower()
            if tst not in active_statuses:
                continue
            cand_keys = _task_candidate_keys(task)
            if not cand_keys:
                unexplained_active_count += 1
                continue

            task_md = _task_meta_dict(task)
            task_kind = _infer_task_kind(task)

            # 1. 查找是否已对齐到现有活跃记录（优先匹配 nodeId/outputNodeId/configNodeId/id）
            matched_id = next(
                (k for k in cand_keys if k in running_videos or k in running_images or k in unknown_active),
                None,
            )
            if matched_id is not None:
                if matched_id in running_videos:
                    if task_kind == "image":
                        merge_conflicts.append(f"{matched_id}: 节点为video而实时任务为image")
                    merged, confs = _merge_billing_meta(running_videos[matched_id]["meta"], task_md)
                    running_videos[matched_id]["meta"] = merged
                    for c in confs:
                        merge_conflicts.append(f"{matched_id}: {c}")
                elif matched_id in running_images:
                    if task_kind == "video":
                        merge_conflicts.append(f"{matched_id}: 节点为image而实时任务为video")
                    merged, _ = _merge_billing_meta(running_images[matched_id]["meta"], task_md)
                    running_images[matched_id]["meta"] = merged
                else:
                    # 原本未归类的节点通过实时任务获得类型信息后可归类
                    entry = unknown_active.pop(matched_id)
                    merged, confs = _merge_billing_meta(entry["meta"], task_md)
                    for c in confs:
                        merge_conflicts.append(f"{matched_id}: {c}")
                    if task_kind == "video":
                        running_videos[matched_id] = {"id": matched_id, "title": entry["title"], "status": tst, "meta": merged}
                    elif task_kind == "image":
                        running_images[matched_id] = {"id": matched_id, "title": entry["title"], "status": tst, "meta": merged}
                    else:
                        unknown_active[matched_id] = {"id": matched_id, "title": entry["title"], "status": tst, "meta": merged}
                continue

            # 2. 未在活跃集合中，尝试匹配画布中的静默/关联节点以补全元数据
            matched_node = next((node_map[k] for k in cand_keys if k in node_map), None)
            canonical_id = str(matched_node["id"]) if matched_node is not None else cand_keys[0]
            base_md = dict((matched_node or {}).get("metadata") or {})
            merged_md, confs = _merge_billing_meta(base_md, task_md)
            for c in confs:
                merge_conflicts.append(f"{canonical_id}: {c}")

            node_kind = "unknown"
            if matched_node is not None:
                if _is_video_node(matched_node):
                    node_kind = "video"
                elif _is_image_node(matched_node):
                    node_kind = "image"

            if node_kind != "unknown" and task_kind != "unknown" and node_kind != task_kind:
                merge_conflicts.append(f"{canonical_id}: 节点类型({node_kind})与任务类型({task_kind})冲突")
                unknown_active[canonical_id] = {"id": canonical_id, "title": str(task.get("title") or canonical_id)[:48], "status": tst, "meta": merged_md}
            else:
                final_kind = node_kind if node_kind != "unknown" else task_kind
                title_val = str((matched_node or {}).get("title") or task.get("title") or canonical_id).splitlines()[0][:48]
                if final_kind == "video":
                    running_videos[canonical_id] = {"id": canonical_id, "title": title_val, "status": tst, "meta": merged_md}
                elif final_kind == "image":
                    running_images[canonical_id] = {"id": canonical_id, "title": title_val, "status": tst, "meta": merged_md}
                else:
                    unknown_active[canonical_id] = {"id": canonical_id, "title": title_val, "status": tst, "meta": merged_md}

        if status_summary:
            summary_active = int(status_summary.get("running", 0)) + int(status_summary.get("queued", 0))
            accounted = len(running_videos) + len(running_images) + len(unknown_active) + unexplained_active_count
            if summary_active > accounted:
                unexplained_active_count += summary_active - accounted

    # 全部对齐与元数据合并完毕后，统一按合并结果计算视频槽位与最长时长
    for v in running_videos.values():
        tier, w = video_slot_weight(v["meta"], limits)
        v["tier"] = tier
        v["weight"] = w
        try:
            max_active_sec = max(max_active_sec, float(v["meta"].get("seconds") or v["meta"].get("duration") or 5))
        except (TypeError, ValueError):
            pass

    unknown_total = len(unknown_active) + unexplained_active_count
    needs_verification = unknown_total > 0 or len(merge_conflicts) > 0

    video_slot_used = round(sum(v["weight"] for v in running_videos.values()), 2)
    image_slot_used = len(running_images)
    max_v = float(limits.get("video_concurrency", 3.0))
    max_i = int(limits.get("image_concurrency", 4))

    if needs_verification:
        # 存在无法归类的活跃任务时，保守暂停新提交并提示先核实实时队列
        safe_by_tier = {"short": 0, "medium": 0, "long": 0, "ref2va": 0}
        safe_images = 0
    else:
        rem_v = max(0.0, round(max_v - video_slot_used, 4))
        w_short = float(limits.get("short_shot_weight", 1.0))
        w_med = float(limits.get("medium_shot_weight", 1.25))
        w_long = float(limits.get("long_shot_weight", 1.5))
        w_ref = float(limits.get("ref2va_weight", 2.0))
        safe_by_tier = {
            "short": int(math.floor(rem_v / w_short)) if w_short > 0 else 0,
            "medium": int(math.floor(rem_v / w_med)) if w_med > 0 else 0,
            "long": int(math.floor(rem_v / w_long)) if w_long > 0 else 0,
            "ref2va": int(math.floor(rem_v / w_ref)) if w_ref > 0 else 0,
        }
        safe_images = max(0, max_i - image_slot_used)

    # 自适应轮询间隔建议（存在未归类活跃任务时也不得返回 0s）
    if running_videos:
        poll_sec = 240 if max_active_sec >= 10 else 150
    elif needs_verification:
        poll_sec = 60
    elif running_images:
        poll_sec = 45
    else:
        poll_sec = 0

    over_video_limit = video_slot_used > max_v
    over_image_limit = image_slot_used > max_i

    return {
        "total_nodes": len(nodes),
        "weights_are_configurable_estimates": True,
        "needs_verification": needs_verification,
        "merge_conflicts": merge_conflicts,
        "unknown_active": {
            "count": unknown_total,
            "ids": list(unknown_active.keys()),
            "unlisted_summary_count": unexplained_active_count,
        },
        "video_queue": {
            "active_count": len(running_videos),
            "weighted_slots_used": video_slot_used,
            "max_slots": max_v,
            "over_limit": over_video_limit,
            "safe_to_submit": safe_by_tier,
            "safe_to_submit_short": safe_by_tier["short"],
            "safe_to_submit_medium": safe_by_tier["medium"],
            "safe_to_submit_long": safe_by_tier["long"],
            "safe_to_submit_ref2va": safe_by_tier["ref2va"],
            "active_ids": list(running_videos.keys()),
        },
        "image_queue": {
            "active_count": image_slot_used,
            "max_slots": max_i,
            "over_limit": over_image_limit,
            "safe_to_submit": safe_images,
            "active_ids": list(running_images.keys()),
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
    st = vq["safe_to_submit"]
    lines = [
        f"Nodes: {res['total_nodes']} | "
        f"Video(est): {vq['active_count']} active ({vq['weighted_slots_used']}/{vq['max_slots']} slots, "
        f"submit<= short:{st['short']} med:{st['medium']} long:{st['long']} ref2va:{st['ref2va']}) | "
        f"Image: {iq['active_count']}/{iq['max_slots']} (submit<= {iq['safe_to_submit']})",
        f"UnknownActive: {res['unknown_active']['count']} | Completed(new): {len(res['newly_completed'])} | "
        f"Idle: {len(res['idle_configs'])} | Failed: {len(res['failed_nodes'])} | Next poll: {res['recommended_poll_sec']}s",
    ]
    if res["needs_verification"]:
        lines.append("  [WAIT/VERIFY] 实时状态存在无法归类的活跃任务，已暂扣全部新投递配额，请先核实实时队列详情。")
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
    ap = argparse.ArgumentParser(description="画布 GPU 队列并发水位守护与紧凑摘要工具（配合实时 generation_get_status 使用）")
    ap.add_argument("--state", required=True, help="canvas_get_state 落盘 JSON 路径")
    ap.add_argument("--status", default="", help="实时 generation_get_status 落盘 JSON 路径（推荐必传）")
    ap.add_argument("--project-state", default="", help="可选项目 state.json（过滤已收片节点）")
    ap.add_argument("--config", default="", help="可选 config.json 路径")
    ap.add_argument("--max-video-slots", type=float, default=0.0, help="覆盖视频最大加权并发槽位")
    ap.add_argument("--max-image-slots", type=int, default=0, help="覆盖生图最大并发槽位")
    ap.add_argument("--json", action="store_true", help="输出紧凑 JSON")
    ap.add_argument("--strict", action="store_true", help="视频/生图任一超并发、存在未归类活跃任务或高风险配置时返回退出码 1")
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
        or res["needs_verification"]
        or res["video_queue"]["over_limit"]
        or res["image_queue"]["over_limit"]
    ):
        sys.exit(1)


if __name__ == "__main__":
    main()
