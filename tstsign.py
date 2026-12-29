#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
塔斯汀小程序每日签到脚本
适配抓包：mmbiz.qpic.cn_2026_12_17_16_42_48.har
小程序版本：3.97.0 / 页面构建：570

本次接口变化：
1. 会员信息改为 POST /api/minic/shop/intelligence/member/getMemberDetail/signAndPoint
   返回 result.memberInfo；其中 phone / phoneEncrypted 已是加密字符串，
   签到时必须原样作为 memberPhone 提交，不能提交明文手机号。
2. 签到接口改为 POST /api/sign/member/signV2/sign。
3. 签到活动 ID 不再按月死算：优先从 Banner 的 SIGN 条目解析，
   失败时再按校正后的公式估算，并在附近扫描确认。
4. 仅执行签到，不调用任何积分抽奖接口（/api/market/draw/*）。
   Banner 中 jumpCode=DRAW 的抽奖入口会被明确忽略。
"""

from __future__ import annotations

import argparse
import json
import os
import random
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

import requests

API_HOST = "https://sss-web.tastientech.com"

MEMBER_DETAIL_PATH = "/api/minic/shop/intelligence/member/getMemberDetail/signAndPoint"
BANNER_LIST_PATH = "/api/minic/shop/intelligence/banner/c/list/sign"
SIGN_INFO_PATH = "/api/sign/member/signInfoV2"
SIGN_DO_PATH = "/api/sign/member/signV2/sign"

APP_VERSION = os.getenv("TASTI_VERSION", "3.97.0")
APP_BUILD = os.getenv("TASTI_BUILD", "570")

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/144.0.0.0 Safari/537.36 "
    "MicroMessenger/7.0.20.1781(0x6700143B) NetType/WIFI "
    "MiniProgramEnv/Windows WindowsWechat/WMPF "
    "WindowsWechat(0x63090a13) UnifiedPCWindowsWechat(0xf2542035) XWEB/26134"
)

# 抓包中 banner/c/list/sign 携带的门店上下文。仅用于自动发现签到 activityId，
# 可用环境变量覆盖；不影响用户账号本身。
DEFAULT_SHOP_ID = "22024"
DEFAULT_WX_CHANNEL_ID = "1183"
DEFAULT_LONGITUDE = "138093.6976559311"
DEFAULT_LATITUDE = "47754.8615179203"
DEFAULT_SHOP_DISTANCE = "479"

# activityId 按月大致递增。抓包确认 2026-12 为 79；
# 公式只做兜底，真正优先使用 Banner 返回的 activityId。
BASE_YEAR = 2025
BASE_MONTH = 5
BASE_ACTIVITY_ID = 60
NEIGHBOR_SCAN_RANGE = 12

CHINA_TZ = timezone(timedelta(hours=8))

COMMON_HEADERS = {
    "channel": "1",
    "content-type": "application/json",
    "version": APP_VERSION,
    "Accept": "*/*",
    "User-Agent": USER_AGENT,
    "Referer": f"https://servicewechat.com/wx557473f23153a429/{APP_BUILD}/page-frame.html",
    "Accept-Language": "zh-CN,zh;q=0.9",
    "xweb_xhr": "1",
}


def _parse_tokens(raw: str) -> list[str]:
    """解析每行一个 token，兼容环境变量中被转义成字面量 \\n 的写法。"""
    raw = raw.replace("\\n", "\n")
    tokens: list[str] = []
    seen: set[str] = set()
    for line in raw.splitlines():
        token = line.strip().strip('"').strip("'").strip()
        if not token or token.startswith("#"):
            continue
        if token not in seen:
            seen.add(token)
            tokens.append(token)
    return tokens


def get_tokens(explicit_file: Optional[str] = None) -> list[str]:
    """优先读取环境变量 TASTI_TOKEN，其次读取 tokens.txt。"""
    tokens = _parse_tokens(os.getenv("TASTI_TOKEN", ""))
    if tokens:
        return tokens

    token_file = Path(explicit_file) if explicit_file else Path(__file__).with_name("tokens.txt")
    if token_file.is_file():
        try:
            return _parse_tokens(token_file.read_text(encoding="utf-8-sig"))
        except OSError:
            return []
    return []


def get_shop_id() -> str:
    return os.getenv("TASTI_SHOP_ID", DEFAULT_SHOP_ID).strip()


def build_headers(token: str) -> dict[str, str]:
    headers = dict(COMMON_HEADERS)
    headers["user-token"] = token
    shop_id = get_shop_id()
    if shop_id:
        headers["gray-shop-id"] = shop_id
    return headers


def create_session() -> requests.Session:
    return requests.Session()


def post_json(
    session: requests.Session,
    headers: dict[str, str],
    path: str,
    payload: dict[str, Any],
    timeout: float = 10.0,
    retries: int = 2,
    retry_delay: float = 0.8,
) -> tuple[Optional[dict[str, Any]], Optional[str]]:
    """发送 JSON POST，返回 (响应字典, 错误信息)。"""
    url = API_HOST + path
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    last_err: Optional[Exception] = None

    for attempt in range(retries + 1):
        try:
            resp = session.post(url, headers=headers, data=body, timeout=timeout)
            if resp.status_code != 200:
                return None, f"HTTP {resp.status_code}: {resp.text[:160]}"
            try:
                data = resp.json()
            except ValueError:
                return None, f"响应不是合法 JSON: {resp.text[:160]}"
            if not isinstance(data, dict):
                return None, f"响应 JSON 类型异常: {type(data).__name__}"
            return data, None
        except requests.RequestException as exc:
            last_err = exc
            if attempt < retries:
                time.sleep(retry_delay * (attempt + 1))

    return None, f"请求异常: {last_err}"


def china_now() -> datetime:
    return datetime.now(CHINA_TZ)


def calculate_activity_id(now: Optional[datetime] = None) -> int:
    """按月份估算 activityId；2026-12 对应 79。"""
    now = now or china_now()
    months_passed = (now.year - BASE_YEAR) * 12 + (now.month - BASE_MONTH)
    return BASE_ACTIVITY_ID + months_passed


def get_member_info(
    session: requests.Session,
    headers: dict[str, str],
    timeout: float = 10.0,
) -> tuple[Optional[dict[str, Any]], Optional[str]]:
    data, err = post_json(
        session, headers, MEMBER_DETAIL_PATH, {}, timeout=timeout, retries=2
    )
    if err:
        return None, err
    if data.get("code") != 200:
        return None, f"code={data.get('code')}, msg={data.get('msg')}"

    result = data.get("result")
    if not isinstance(result, dict) or not isinstance(result.get("memberInfo"), dict):
        return None, "返回结果缺少 result.memberInfo"
    return result, None


def get_sign_info(
    session: requests.Session,
    headers: dict[str, str],
    activity_id: int,
    timeout: float = 10.0,
    retries: int = 1,
) -> tuple[Optional[dict[str, Any]], Optional[str]]:
    return post_json(
        session,
        headers,
        SIGN_INFO_PATH,
        {"activityId": activity_id},
        timeout=timeout,
        retries=retries,
    )


def is_activity_active(
    data: Optional[dict[str, Any]],
    now_ms: int,
    expected_id: Optional[int] = None,
) -> bool:
    """确认 signInfoV2 返回的是当前有效签到活动。"""
    if not isinstance(data, dict) or data.get("code") != 200:
        return False

    result = data.get("result")
    if not isinstance(result, dict):
        return False
    activity = result.get("activityInfo")
    if not isinstance(activity, dict) or not activity:
        return False

    returned_id = activity.get("activityId")
    if expected_id is not None and returned_id is not None:
        try:
            if int(returned_id) != int(expected_id):
                return False
        except (TypeError, ValueError):
            return False

    start_time = activity.get("startTime")
    end_time = activity.get("endTime")
    if start_time is not None:
        try:
            if now_ms < int(start_time):
                return False
        except (TypeError, ValueError):
            pass
    if end_time is not None:
        try:
            if now_ms > int(end_time):
                return False
        except (TypeError, ValueError):
            pass
    return True


def _env_float(name: str, default: str) -> float:
    try:
        return float(os.getenv(name, default).strip())
    except (TypeError, ValueError):
        return float(default)


def _env_int(name: str, default: str) -> int:
    try:
        return int(os.getenv(name, default).strip())
    except (TypeError, ValueError):
        return int(default)


def discover_activity_from_banner(
    session: requests.Session,
    headers: dict[str, str],
    member: dict[str, Any],
    timeout: float = 10.0,
) -> Optional[int]:
    """从 Banner 列表中只取 jumpCode=SIGN 的条目，忽略 DRAW 抽奖条目。"""
    shop_id = _env_int("TASTI_SHOP_ID", DEFAULT_SHOP_ID)
    shop_distance = _env_int("TASTI_SHOP_DISTANCE", DEFAULT_SHOP_DISTANCE)
    longitude = _env_float("TASTI_LONGITUDE", DEFAULT_LONGITUDE)
    latitude = _env_float("TASTI_LATITUDE", DEFAULT_LATITUDE)

    payload: dict[str, Any] = {
        "shopDistance": shop_distance,
        "nearShopId": shop_id,
        "shopId": shop_id,
        "longitude": longitude,
        "latitude": latitude,
        "wxChannelId": os.getenv("TASTI_WX_CHANNEL_ID", DEFAULT_WX_CHANNEL_ID).strip(),
        "lat": latitude,
        "lon": longitude,
    }

    phone = member.get("phone") or member.get("phoneEncrypted")
    for key, value in (
        ("birthday", member.get("birthday")),
        ("gender", member.get("gender")),
        ("nickName", member.get("nickName")),
        ("phone", phone),
    ):
        if value is not None:
            payload[key] = value

    data, err = post_json(
        session, headers, BANNER_LIST_PATH, payload, timeout=timeout, retries=1
    )
    if err or not data or data.get("code") != 200:
        return None

    result = data.get("result")
    items: Any = result
    if isinstance(result, dict):
        for key in ("list", "bannerList", "records"):
            if isinstance(result.get(key), list):
                items = result[key]
                break
    if not isinstance(items, list):
        return None

    for item in items:
        if not isinstance(item, dict):
            continue
        # 只处理签到 Banner；jumpCode=DRAW 属于抽奖，绝不调用。
        if item.get("jumpCode") != "SIGN":
            continue
        jump_para = item.get("jumpPara")
        if not jump_para:
            continue
        try:
            para = json.loads(jump_para) if isinstance(jump_para, str) else jump_para
            if not isinstance(para, dict):
                continue
            activity_id = int(para.get("activityId"))
        except (TypeError, ValueError, json.JSONDecodeError):
            continue
        if activity_id > 0:
            return activity_id
    return None


def resolve_activity_id(
    session: requests.Session,
    headers: dict[str, str],
    member: dict[str, Any],
    timeout: float = 10.0,
    override: Optional[int] = None,
) -> Optional[int]:
    """确定当前有效的签到 activityId。"""
    if override is None:
        env_override = os.getenv("TASTI_ACTIVITY_ID", "").strip()
        if env_override:
            override = env_override  # type: ignore[assignment]

    if override is not None:
        try:
            activity_id = int(override)
            print(f"📅 使用指定的 activityId: {activity_id}")
            return activity_id
        except (TypeError, ValueError):
            print("⚠️ 指定的 activityId 不是数字，已忽略")

    now_ms = int(time.time() * 1000)

    # 1) 优先使用 Banner 中 SIGN 入口的 activityId（最准确）。
    banner_id = discover_activity_from_banner(session, headers, member, timeout=timeout)
    if banner_id is not None:
        banner_data, _ = get_sign_info(
            session, headers, banner_id, timeout=timeout, retries=0
        )
        if is_activity_active(banner_data, now_ms, expected_id=banner_id):
            print(f"✅ 从 Banner 识别到签到活动 activityId: {banner_id}")
            return banner_id

    # 2) 公式估算（已按抓包校正，2026-12 -> 79）。
    guess = calculate_activity_id()
    guess_data, _ = get_sign_info(
        session, headers, guess, timeout=timeout, retries=0
    )
    if is_activity_active(guess_data, now_ms, expected_id=guess):
        return guess

    print(f"⚠️ 公式估算的 activityId={guess} 无效，开始扫描附近活动...")

    # 3) 在估算值附近扫描，优先检查更接近的数字。
    for offset in range(1, NEIGHBOR_SCAN_RANGE + 1):
        for activity_id in (guess - offset, guess + offset):
            if activity_id <= 0 or activity_id == banner_id:
                continue
            data, _ = get_sign_info(
                session, headers, activity_id, timeout=timeout, retries=0
            )
            if is_activity_active(data, now_ms, expected_id=activity_id):
                print(f"✅ 找到当前签到活动 activityId: {activity_id}")
                return activity_id
            time.sleep(0.15)

    print(f"❌ 未能确认当前签到活动（已尝试 Banner、activityId={guess} 及附近 {NEIGHBOR_SCAN_RANGE} 个编号）")
    print("👉 可从抓包中取出 activityId，通过 --activity-id 或 TASTI_ACTIVITY_ID 手动指定")
    return None


def _print_rewards(rewards: Any) -> None:
    names: list[str] = []
    if isinstance(rewards, list):
        for item in rewards:
            if isinstance(item, dict):
                names.append(str(item.get("rewardName") or "未知奖励"))
    print(f"🎁 获得奖励：{', '.join(names) if names else '无'}")


def process_account(
    index: int,
    token: str,
    activity_cache: dict[str, Optional[int]],
    args: argparse.Namespace,
) -> bool:
    print(f"========== 🧾 账号 {index} ==========")
    session = create_session()
    headers = build_headers(token)

    try:
        result, err = get_member_info(session, headers, timeout=args.timeout)
        if err:
            print(f"❌ 获取会员信息失败：{err}")
            return False

        member = result.get("memberInfo") or {}
        name = str(member.get("nickName") or "未知")
        phone_enc = member.get("phone") or member.get("phoneEncrypted")

        point_obj = result.get("myPoint")
        point = point_obj.get("point") if isinstance(point_obj, dict) else None
        point_text = f" | ⭐ 积分: {point}" if point is not None else ""
        print(f"👤 昵称: {name}{point_text}")

        if not phone_enc:
            print("❌ 会员信息缺少加密手机号字段，无法签到")
            return False

        signed_in_cache = activity_cache.get("id")
        if signed_in_cache is None:
            resolved = resolve_activity_id(
                session,
                headers,
                member,
                timeout=args.timeout,
                override=args.activity_id,
            )
            if resolved is None:
                return False
            activity_cache["id"] = resolved
        activity_id = int(activity_cache["id"])  # type: ignore[arg-type]
        print(f"📅 当前 activityId: {activity_id}")

        info, info_err = get_sign_info(
            session, headers, activity_id, timeout=args.timeout
        )
        if info_err:
            print(f"⚠️ 查询签到状态失败：{info_err}")
        elif info and info.get("code") == 200:
            res = info.get("result") or {}
            activity_info = res.get("activityInfo") or {}
            member_sign_info = res.get("signMemberInfo") or {}

            if activity_info.get("name"):
                print(f"🎯 活动: {activity_info.get('name')}")

            if not is_activity_active(
                info, int(time.time() * 1000), expected_id=activity_id
            ):
                print(f"⚠️ activityId={activity_id} 对应的活动不在有效期内")
                return False

            if bool(member_sign_info.get("todaySign")):
                continuous = member_sign_info.get("continuousNum", 0)
                print(f"🔁 今日已签到（连续签到 {continuous} 天），跳过")
                return True
        else:
            code = info.get("code") if info else None
            msg = info.get("msg") if info else ""
            print(f"⚠️ 查询签到状态返回异常：code={code}, msg={msg}")

        if args.dry_run:
            print("🧪 演练模式：未执行签到")
            return True

        # 注意：memberPhone 必须是加密字符串，原样提交，不能 URL 解码或改明文。
        payload = {
            "activityId": activity_id,
            "memberName": name,
            "memberPhone": phone_enc,
        }
        data, err = post_json(
            session,
            headers,
            SIGN_DO_PATH,
            payload,
            timeout=args.timeout,
            retries=0,  # 签到不可自动重试，避免重复请求
        )
        if err:
            print(f"❌ 签到请求失败：{err}")
            return False

        code = data.get("code")
        msg = str(data.get("msg") or "")
        sign_result = data.get("result") if isinstance(data.get("result"), dict) else {}

        if code == 200:
            continuous = sign_result.get("continuousNum", 0)
            rewards = sign_result.get("rewardInfoList")
            print(f"✅ 签到成功！连续签到：{continuous} 天")
            _print_rewards(rewards)
            return True

        if code == 500 and any(word in msg for word in ("已签到", "重复签到")):
            print(f"🔁 {msg}")
            return True

        if code == 500:
            print(f"🔁 {msg or '服务端返回 code=500'}")
            return False

        print(f"⚠️ 未知签到状态（code={code}）：{msg}")
        return False
    finally:
        session.close()


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="塔斯汀小程序每日签到（适配 2026-12-17 抓包，仅签到不抽奖）"
    )
    parser.add_argument(
        "-f",
        "--tokens-file",
        default=None,
        help="token 文件路径，每行一个 token（默认读取脚本同目录 tokens.txt）",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="只查询会员信息和签到状态，不执行签到",
    )
    parser.add_argument(
        "--activity-id",
        type=int,
        default=None,
        help="手动指定 activityId（也可用环境变量 TASTI_ACTIVITY_ID）",
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=1.5,
        help="账号间隔秒数（默认 1.5，另加 0~0.5 秒随机抖动）",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=10.0,
        help="单次请求超时秒数（默认 10）",
    )
    return parser.parse_args(argv)


def main(argv: Optional[list[str]] = None) -> int:
    args = parse_args(argv)
    tokens = get_tokens(args.tokens_file)
    if not tokens:
        print("⚠️ 未找到 token：TASTI_TOKEN 环境变量为空，且没有可用的 tokens.txt")
        print("👉 PowerShell 设置方式：")
        print('   $env:TASTI_TOKEN = "token1`ntoken2"')
        print("👉 或在脚本同目录创建 tokens.txt，每行写一个 token")
        return 1

    print(f"🔍 检测到 {len(tokens)} 个账号，开始执行...\n")
    activity_cache: dict[str, Optional[int]] = {"id": args.activity_id}
    ok_count = 0
    fail_count = 0

    for index, token in enumerate(tokens, 1):
        try:
            ok = process_account(index, token, activity_cache, args)
        except KeyboardInterrupt:
            print("\n⏹️ 已手动中断")
            break
        except Exception as exc:
            print(f"🚨 账号 {index} 处理异常：{exc}")
            ok = False

        if ok:
            ok_count += 1
        else:
            fail_count += 1
        print()

        if index < len(tokens) and args.interval > 0:
            time.sleep(args.interval + random.uniform(0, 0.5))

    print(f"📊 执行完成：成功/已签到 {ok_count} 个，失败/未成功 {fail_count} 个")
    return 0 if fail_count == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
