#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""禅道工时自动补记（本地定时任务，仅用标准库）

规则:
  1. 周六/周日不执行
  2. 今日已有工时 -> 不写入
  3. 只对"业务类"任务记工时
  4. 时长 = 最后一次使用禅道的时间 - 今日 09:00，总时长必须 > 8

用法:
  python3 fill_worklog.py --dry-run     # 只打印计划
  python3 fill_worklog.py               # 实际写入
"""

import argparse
import datetime as dt
import json
import math
import os
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_CONFIG = os.path.expanduser("~/.config/zentao-worklog/config.json")
DEFAULT_STATE = os.path.expanduser("~/.local/state/zentao-worklog/state.json")

ENDPOINTS = {
    "token": "/api.php/v1/tokens",
    "me": "/api.php/v1/user",
    "my_tasks": "/api.php/v1/my/tasks",
    "today_efforts": "/api.php/v1/my/efforts",
    "add_effort": "/api.php/v1/tasks/{task_id}/efforts",
}


def log(msg):
    print(f"[{dt.datetime.now():%Y-%m-%d %H:%M:%S}] {msg}", flush=True)


def die(msg):
    log(f"错误: {msg}")
    sys.exit(1)


# ---------------------------------------------------------------- 配置 / 状态

def load_config(path):
    if not os.path.exists(path):
        die(f"找不到配置文件 {path}，请先按 config.example.json 创建")
    with open(path, encoding="utf-8") as f:
        cfg = json.load(f)
    env_map = {
        "base_url": "ZT_BASE_URL",
        "account": "ZT_ACCOUNT",
        "password": "ZT_PASSWORD",
        "token": "ZT_TOKEN",
    }
    for key, env in env_map.items():
        if os.environ.get(env):
            cfg[key] = os.environ[env]
    for key in ("base_url", "account"):
        if not cfg.get(key):
            die(f"配置缺少 {key}（也可用环境变量 ZT_BASE_URL / ZT_ACCOUNT）")
    cfg.setdefault("work_start", "09:00")
    cfg.setdefault("min_total_hours", 8.5)
    cfg.setdefault("max_total_hours", 13.0)
    cfg.setdefault("hours_step", 0.5)
    cfg.setdefault("work_note", "{task} - 业务开发")
    cfg.setdefault("last_use", {"mode": "now"})
    cfg.setdefault("task_filter", {})
    cfg["task_filter"].setdefault("include_keywords", [])
    cfg["task_filter"].setdefault("exclude_keywords", [])
    cfg["task_filter"].setdefault("task_ids", [])
    cfg["endpoints"] = {**ENDPOINTS, **cfg.get("endpoints", {})}
    return cfg


def read_state(path):
    if not os.path.exists(path):
        return {}
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def write_state(path, state):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


# ---------------------------------------------------------------- 禅道 API

def first_list(payload):
    """从响应里找出第一个由字典组成的列表。"""
    if isinstance(payload, list):
        return [x for x in payload if isinstance(x, dict)]
    if isinstance(payload, dict):
        for value in payload.values():
            found = first_list(value)
            if found:
                return found
    return []


class Zentao:
    def __init__(self, cfg):
        self.cfg = cfg
        self.base = cfg["base_url"].rstrip("/")
        self.ep = cfg["endpoints"]
        self.token = cfg.get("token") or ""

    def request(self, method, path, params=None, body=None):
        url = self.base + path
        if params:
            url += ("&" if "?" in url else "?") + urllib.parse.urlencode(params)
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Content-Type", "application/json")
        if self.token:
            req.add_header("Token", self.token)
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                raw = resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:300]
            die(f"{method} {path} 返回 HTTP {exc.code}: {detail}")
        except urllib.error.URLError as exc:
            die(f"{method} {path} 无法连接 {self.base}: {exc.reason}")
        try:
            return json.loads(raw) if raw.strip() else {}
        except ValueError:
            die(f"{method} {path} 返回的不是 JSON，请检查 base_url 是否正确")

    def login(self):
        if self.token:
            return
        if not self.cfg.get("password"):
            die("配置缺少 password（也可用环境变量 ZT_PASSWORD），或直接提供 token")
        res = self.request(
            "POST",
            self.ep["token"],
            body={"account": self.cfg["account"], "password": self.cfg["password"]},
        )
        self.token = res.get("token") or (res.get("data") or {}).get("token") or ""
        if not self.token:
            die("登录失败，响应中没有 token")

    def today_total(self, day):
        res = self.request("GET", self.ep["today_efforts"], params={"date": day})
        total = 0.0
        for item in first_list(res):
            if str(item.get("date", ""))[:10] != day:
                continue
            total += float(item.get("consumed") or 0)
        return total

    def my_tasks(self):
        return first_list(self.request("GET", self.ep["my_tasks"]))

    def add_effort(self, task, day, hours, note):
        left = task.get("left")
        left_after = max(0.0, float(left) - hours) if str(left or "").replace(".", "").isdigit() else 0
        body = {
            "date": day,
            "consumed": hours,
            "left": left_after,
            "work": note,
            "objectType": "task",
            "objectID": int(task["id"]),
        }
        path = self.ep["add_effort"].format(task_id=task["id"])
        return self.request("POST", path, body=body)


# ---------------------------------------------------------------- 业务逻辑

def resolve_last_use(cfg, now, override):
    """最后一次使用禅道的时间。"""
    text = override or cfg["last_use"].get("value")
    mode = "fixed" if override else cfg["last_use"].get("mode", "now")

    if mode == "cmd":
        cmd = cfg["last_use"].get("cmd") or die("last_use.mode=cmd 但未配置 last_use.cmd")
        try:
            out = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=30)
        except subprocess.SubprocessError as exc:
            die(f"last_use.cmd 执行失败: {exc}")
        text = out.stdout.strip().splitlines()[-1] if out.stdout.strip() else ""
        if not text:
            log(f"last_use.cmd 无输出，回退为当前时间（{out.stderr.strip()[:120]}）")
            return now
    elif mode == "now":
        return now

    if not text:
        return now
    for fmt in ("%H:%M", "%H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S"):
        try:
            parsed = dt.datetime.strptime(text, fmt)
        except ValueError:
            continue
        if fmt.startswith("%H"):
            return now.replace(hour=parsed.hour, minute=parsed.minute, second=0, microsecond=0)
        return parsed
    die(f"无法解析最后一次使用时间: {text!r}（支持 HH:MM 或 YYYY-MM-DD HH:MM）")


def compute_hours(cfg, day, last_use, now):
    start = dt.datetime.strptime(f"{day} {cfg['work_start']}", "%Y-%m-%d %H:%M")
    if last_use < start:
        log(f"最后使用时间 {last_use:%H:%M} 早于上班时间，按上班时间处理")
        last_use = start
    raw = (last_use - start).total_seconds() / 3600
    log(f"最后使用 {last_use:%H:%M} - 上班 {cfg['work_start']} = {raw:.2f} 小时")

    step = float(cfg["hours_step"])
    hours = round(min(raw, float(cfg["max_total_hours"])) / step) * step
    if hours <= 8:
        log(f"按差值不足/接近 8 小时，补足到 {cfg['min_total_hours']} 小时")
        hours = float(cfg["min_total_hours"])
    return round(hours, 2)


def pick_tasks(zt, cfg):
    flt = cfg["task_filter"]
    wanted_ids = {int(i) for i in flt.get("task_ids") or []}
    include = flt.get("include_keywords") or []
    exclude = flt.get("exclude_keywords") or []

    picked = []
    for task in zt.my_tasks():
        try:
            task_id = int(task.get("id"))
        except (TypeError, ValueError):
            continue
        name = str(task.get("name", ""))
        if wanted_ids:
            if task_id in wanted_ids:
                picked.append(task)
            continue
        if any(word and word in name for word in exclude):
            continue
        if include and not any(word and word in name for word in include):
            continue
        picked.append(task)
    return picked


def split_hours(tasks, hours, step):
    count = len(tasks)
    per = math.floor(hours / count / step) * step
    plan = [(task, round(per, 2)) for task in tasks]
    remainder = round(hours - per * count, 2)
    if remainder > 0:
        plan[0] = (plan[0][0], round(plan[0][1] + remainder, 2))
    return plan


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", default=DEFAULT_CONFIG)
    parser.add_argument("--state", default=DEFAULT_STATE)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--last-use", help="覆盖最后一次使用时间，如 18:40")
    args = parser.parse_args()

    now = dt.datetime.now()
    if now.weekday() >= 5:
        log(f"{now:%Y-%m-%d} 是{'周六' if now.weekday() == 5 else '周日'}，不写")
        return 0

    cfg = load_config(args.config)
    day = now.strftime("%Y-%m-%d")

    state = read_state(args.state)
    if state.get("written_date") == day:
        log(f"{day} 已由本脚本写入过（{state.get('total')} 小时），跳过")
        return 0

    zt = Zentao(cfg)
    zt.login()

    existing = zt.today_total(day)
    if existing > 0:
        log(f"{day} 已有工时 {existing:g} 小时，跳过")
        return 0

    last_use = resolve_last_use(cfg, now, args.last_use)
    hours = compute_hours(cfg, day, last_use, now)

    tasks = pick_tasks(zt, cfg)
    if not tasks:
        die("没有匹配到业务任务，请检查 task_filter.include_keywords / exclude_keywords 或 task_ids")

    plan = split_hours(tasks, hours, float(cfg["hours_step"]))
    total = round(sum(h for _, h in plan), 2)
    if total <= 8:
        die(f"计划总时长 {total} 小时未超过 8 小时")

    log(f"计划写入 {len(plan)} 个任务，合计 {total} 小时:")
    for task, h in plan:
        log(f"  - #{task.get('id')} {task.get('name')} -> {h} 小时")

    if args.dry_run:
        log("dry-run 模式，不写入")
        return 0

    for task, h in plan:
        note = cfg["work_note"].format(task=task.get("name", ""), date=day)
        zt.add_effort(task, day, h, note)
        log(f"已写入 #{task.get('id')} {h} 小时")

    verified = zt.today_total(day)
    if verified <= 8:
        die(f"回读校验失败：今日工时 {verified:g} 小时，未超过 8 小时")
    log(f"回读校验通过，今日合计 {verified:g} 小时")
    write_state(args.state, {"written_date": day, "total": verified})
    return 0


if __name__ == "__main__":
    sys.exit(main())
