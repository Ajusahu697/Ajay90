import asyncio
import aiohttp
import time
import re
import globals
from config import FOUR_SIM_API_KEY, TEMPOTP_API_KEY, TEMPORASMS_API_KEY
from spyeye import spyeye_client
from utils.google_sheet import log_otp_history
from utils.helpers import (
    log_game_metric,
    add_error_log,
    add_timeline_event,
    update_live_status,
    upsert_live_success_record,
    terminate_gateway_order_async,
    complete_number_once,
)
from game_sequence import get_game_sequence
from primary_game import get_primary_game
from provider.tempotp import TempOTPProvider
from provider.temporasms import TemporaSMSProvider
from provider.otpindia import OTPIndiaProvider
from config import OTP_INDIA_API_KEY


async def fetch_all_inbox_otps_with_time(txn_id, used_otps):
    adjusted_poll_time = time.time()
    all_codes = []

    try:
        async with aiohttp.ClientSession() as session:
            if globals.global_provider == "otpdoctor":
                url = f"https://otpdoctor.in/stubs/handler_api.php?action=getStatus&api_key={globals.global_otpdoctor_api_key}&id={txn_id}"
                async with session.get(url, timeout=5) as response:
                    raw_text = (await response.text()).strip()
                    if raw_text.startswith("STATUS_OK:"):
                        sms_text = raw_text.split(":", 1)[1]
                        all_codes = re.findall(r"\b\d{4}\b|\b\d{6}\b", sms_text)
            elif globals.global_provider == "temporasms":
                raw_text = await TemporaSMSProvider(TEMPORASMS_API_KEY).get_status(session, str(txn_id))
                if raw_text.startswith("STATUS_OK:"):
                    sms_text = raw_text.split(":", 1)[1]
                    all_codes = re.findall(r"\b\d{4}\b|\b\d{6}\b", sms_text)
            elif globals.global_provider == "otpindia":
                raw_text = await OTPIndiaProvider(OTP_INDIA_API_KEY).get_status(session, str(txn_id))
                if raw_text.startswith("STATUS_OK:"):
                    all_codes = re.findall(r"(?<!\d)\d{4}(?!\d)|(?<!\d)\d{6}(?!\d)", raw_text.split(":", 1)[1])
            elif globals.global_provider == "tempotp":
                res = await TempOTPProvider(TEMPOTP_API_KEY).check_sms(session, str(txn_id))
                # TEMPOTP documents the endpoint but not a fixed response schema;
                # search common SMS/code fields recursively and fall back to the
                # serialized response text.
                def _collect_text(obj):
                    values = []
                    if isinstance(obj, dict):
                        for key, value in obj.items():
                            if str(key).lower() in {"sms", "code", "otp", "message", "sms_text", "text"}:
                                values.append(str(value))
                            values.extend(_collect_text(value))
                    elif isinstance(obj, list):
                        for value in obj:
                            values.extend(_collect_text(value))
                    elif isinstance(obj, str):
                        values.append(obj)
                    return values

                texts = _collect_text(res)
                if isinstance(res, str):
                    texts = [res]
                sms_text = " ".join(texts)
                all_codes = re.findall(r"(?<!\d)\d{4}(?!\d)|(?<!\d)\d{6}(?!\d)", sms_text)
            else:
                url = f"https://api.4sim.st/checkSms?apikey={FOUR_SIM_API_KEY}&id={txn_id}"
                async with session.get(url, timeout=5) as response:
                    res = await response.json()
                    sms_text = str(res.get("sms") or res.get("code") or "")
                    if sms_text:
                        all_codes = re.findall(r"\b\d{4}\b|\b\d{6}\b", sms_text)

            if all_codes:
                return [
                    {"code": c, "time": adjusted_poll_time}
                    for c in all_codes
                    if c not in used_otps
                ]
    except Exception:
        pass
    return []


async def _verify_single_track_with_retry(
    session,
    track_data,
    otp,
    max_invalid_retries=2,
    retry_delay=0.8,
):
    """
    Calls spyeye_client.verify_otp using the game's dedicated session/cookies.
    If the response says Invalid/Wrong/Verification failed, retries up to
    `max_invalid_retries` times before returning ("invalid", last_res).
    """
    target_session = track_data.get("app_session") or session
    cookies = track_data.get("cookies") or None
    last_res = {}

    for attempt in range(1, max_invalid_retries + 1):
        verify_res = await spyeye_client.verify_otp(
            target_session,
            track_data["api_name"],
            track_data["request_id"],
            otp,
            cookies=cookies,
        )
        last_res = verify_res if isinstance(verify_res, dict) else {}
        v_msg = str(
            last_res.get("msg") or last_res.get("message") or ""
        ).lower()

        if any(
            x in v_msg
            for x in (
                "timeout",
                "gateway",
                "server error",
                "internal error",
                "connection",
                "temporarily unavailable",
                "502",
                "504",
            )
        ):
            return "uncertain", last_res

        if any(
            x in v_msg
            for x in ("already used", "otp used", "duplicate", "consumed")
        ):
            return "consumed", last_res

        if (
            last_res.get("success") is True
            or last_res.get("status") == "success"
        ):
            return "success", last_res

        if "already" in v_msg or "555" in v_msg:
            return "already", last_res

        is_invalid = any(
            x in v_msg
            for x in (
                "invalid",
                "wrong",
                "incorrect",
                "expired",
                "verification failed",
                "invalid verification code",
            )
        )
        if is_invalid and attempt < max_invalid_retries:
            await asyncio.sleep(retry_delay)
            continue

        if is_invalid:
            return "invalid", last_res

        # Unknown non-success message: retry once if attempts remain
        if attempt < max_invalid_retries:
            await asyncio.sleep(retry_delay)
            continue
        return "invalid", last_res

    return "invalid", last_res


async def route_global_otp(
    phone,
    otp,
    otp_arrival_time,
    session,
    active_requests_tracker,
    used_otps,
    tested_game_otps,
    success_chains_count,
    registered_games_list,
    game_balances_map,
    number_state=None,
    provider_threshold=None,
    txn_id=None,
    poller_stop_event=None,
):
    if otp in used_otps:
        return False

    if number_state is not None and number_state.get("number_completed"):
        return False

    # Full sequence order mapping: Primary game at top, followed by game_sequence.json
    full_sequence = [get_primary_game()] + [
        g for g in get_game_sequence() if g != get_primary_game()
    ]
    sequence_index_map = {game: idx for idx, game in enumerate(full_sequence)}

    # Build candidate order:
    # 1) Current foreground active app (newest foreground request)
    # 2) Other pending / background waiting apps whose OTP was already sent
    #    (so if an OTP belongs to another app waiting in background, its saved
    #     cookies & request_id will test and verify it).
    pending = [
        (g_key, t_data)
        for g_key, t_data in list(active_requests_tracker.items())
        if not t_data.get("completed")
    ]
    if not pending:
        return False

    foreground = [
        (g_key, t_data)
        for g_key, t_data in pending
        if not t_data.get("background_mode")
    ]
    background_waiting = [
        (g_key, t_data)
        for g_key, t_data in pending
        if t_data.get("background_mode")
    ]

    foreground.sort(
        key=lambda item: (
            sequence_index_map.get(item[0], 999),
            item[1].get("send_time", 0),
        ),
        reverse=True,
    )
    background_waiting.sort(
        key=lambda item: item[1].get("send_time", 0),
        reverse=True,
    )

    ordered_candidates = foreground + background_waiting

    for game_key, track_data in ordered_candidates:
        if game_key not in active_requests_tracker:
            continue
        if track_data.get("completed"):
            continue
        if (otp, game_key) in tested_game_otps:
            continue

        send_time = track_data.get("send_time", 0)

        # Block OTPs that arrived way before this game's OTP was sent.
        if otp_arrival_time < (send_time - 5.0):
            continue

        # Block future games whose OTP was sent AFTER this OTP arrived.
        if send_time > (otp_arrival_time + 1.0):
            continue

        tested_game_otps.add((otp, game_key))
        ui_name = track_data["ui_name"]
        result_future = track_data.get("result_future")
        is_bg = bool(track_data.get("background_mode"))

        try:
            track_data["otp_received"] = True
            from utils.cancel_registry import mark_otp
            mark_otp(globals.global_provider, txn_id)

            route_label = (
                f"BG Cookie Try {otp} -> {ui_name}"
                if is_bg
                else f"Global Route {otp} -> {ui_name}"
            )
            await update_live_status(phone, route_label, progress_val=70)

            outcome, verify_res = await _verify_single_track_with_retry(
                session,
                track_data,
                otp,
                max_invalid_retries=2,
                retry_delay=0.8,
            )
            v_msg = str(
                verify_res.get("msg") or verify_res.get("message") or ""
            ).lower()
            v_time = time.time()

            if outcome == "uncertain":
                track_data["verify_response_lost"] = True
                await add_error_log(
                    phone, ui_name, f"Verify uncertain response: {v_msg}"
                )
                await update_live_status(
                    phone, f"{ui_name} Verify Uncertain", progress_val=75
                )
                continue

            if outcome == "consumed":
                used_otps.add(otp)
                break

            if outcome == "success":
                bal_val = (
                    verify_res.get("balance")
                    or verify_res.get("data", {}).get("account_balance", 0)
                )
                bal = "₹" + str(int(float(bal_val)))

                used_otps.add(otp)
                if ui_name not in registered_games_list:
                    success_chains_count[0] += 1
                    registered_games_list.append(ui_name)
                game_balances_map[ui_name] = bal
                await upsert_live_success_record(phone, ui_name, bal)
                if number_state is not None:
                    number_state["otp_received_anywhere"] = True

                async with globals.stats_lock:
                    if (
                        ui_name
                        not in globals.live_stats["registration_summary"]
                    ):
                        globals.live_stats["registration_summary"][ui_name] = 0
                    globals.live_stats["registration_summary"][ui_name] += 1

                await update_live_status(
                    phone,
                    "Background Cookie Success" if is_bg else "Background Success",
                    balance_text=bal,
                    target_game=ui_name,
                    progress_val=100,
                )
                await log_otp_history(
                    phone,
                    ui_name,
                    otp,
                    send_time,
                    otp_arrival_time,
                    v_time,
                    "BG COOKIE CROSS-MATCH SUCCESS" if is_bg else "GLOBAL POLLER SUCCESS",
                )
                await log_game_metric(ui_name, "success")
                await add_timeline_event(
                    phone,
                    f"{'BG Cookie Match' if is_bg else 'Global Poller'} Success -> {ui_name}",
                )

                app_sess = track_data.get("app_session")
                if app_sess is not None and not app_sess.closed:
                    try:
                        await app_sess.close()
                    except Exception:
                        pass

                if (
                    globals.global_provider != "temporasms"
                    and number_state is not None
                    and provider_threshold is not None
                    and success_chains_count[0] >= provider_threshold
                ):
                    track_data["completed"] = True
                    track_data["cleanup_done"] = True
                    if track_data.get("background_mode"):
                        async with globals.background_lock:
                            globals.background_active_tasks = max(
                                0, globals.background_active_tasks - 1
                            )
                    active_requests_tracker.pop(game_key, None)
                    async with globals.tracker_lock:
                        globals.global_active_requests_tracker.pop(
                            f"{phone}_{game_key}", None
                        )
                    if result_future and not result_future.done():
                        result_future.set_result((True, True, bal))

                    await complete_number_once(
                        phone,
                        txn_id,
                        active_requests_tracker,
                        poller_stop_event,
                        number_state,
                        f"{globals.global_provider.upper()} threshold {provider_threshold}",
                    )
                    return True

                track_data["completed"] = True
                track_data["cleanup_done"] = True

                if track_data["background_mode"]:
                    async with globals.background_lock:
                        globals.background_active_tasks = max(
                            0, globals.background_active_tasks - 1
                        )

                active_requests_tracker.pop(game_key, None)
                async with globals.tracker_lock:
                    globals.global_active_requests_tracker.pop(
                        f"{phone}_{game_key}", None
                    )

                if result_future and not result_future.done():
                    result_future.set_result((True, True, bal))
                return True

            if outcome == "already":
                used_otps.add(otp)
                await update_live_status(
                    phone, "Background Already", progress_val=100
                )
                await log_otp_history(
                    phone,
                    ui_name,
                    otp,
                    send_time,
                    otp_arrival_time,
                    None,
                    "GLOBAL POLLER: Already Reg",
                )
                await log_game_metric(ui_name, "already")

                app_sess = track_data.get("app_session")
                if app_sess is not None and not app_sess.closed:
                    try:
                        await app_sess.close()
                    except Exception:
                        pass

                track_data["completed"] = True
                track_data["cleanup_done"] = True

                if track_data["background_mode"]:
                    async with globals.background_lock:
                        globals.background_active_tasks = max(
                            0, globals.background_active_tasks - 1
                        )

                active_requests_tracker.pop(game_key, None)
                async with globals.tracker_lock:
                    globals.global_active_requests_tracker.pop(
                        f"{phone}_{game_key}", None
                    )

                if result_future and not result_future.done():
                    result_future.set_result(("already", True, "₹0"))
                return "already"

            if outcome == "invalid":
                await add_error_log(
                    phone,
                    ui_name,
                    f"Invalid OTP ({otp}) after retry -> trying other waiting apps",
                )
                await update_live_status(
                    phone,
                    f"{ui_name} -> Invalid OTP (Cross-Checking BG...)",
                    progress_val=45,
                )
                # Do NOT mark `otp` in `used_otps` and do NOT close `track_data`:
                # 1) Another background-waiting app may accept this OTP with its cookies.
                # 2) This app stays waiting in background for its own delayed OTP.
                continue

        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            track_data["verify_response_lost"] = True
            await add_error_log(
                phone, ui_name, f"Verify Exception Lost : {type(e).__name__}"
            )
            await update_live_status(
                phone, f"{ui_name} Verify Exception", progress_val=75
            )
            continue
        except Exception as e:
            await add_error_log(
                phone, ui_name, f"Global route error: {type(e).__name__}"
            )
            continue

    return False


async def global_inbox_poller(
    phone,
    txn_id,
    active_requests_tracker,
    used_otps,
    tested_game_otps,
    success_chains_count,
    registered_games_list,
    game_balances_map,
    poller_stop_event,
    number_state=None,
    provider_threshold=None,
):
    async with aiohttp.ClientSession() as session:
        while not poller_stop_event.is_set():
            if number_state is not None and number_state.get("number_completed"):
                break
            try:
                entries = await fetch_all_inbox_otps_with_time(
                    txn_id, used_otps
                )
                for entry in entries:
                    await route_global_otp(
                        phone,
                        entry["code"],
                        entry["time"],
                        session,
                        active_requests_tracker,
                        used_otps,
                        tested_game_otps,
                        success_chains_count,
                        registered_games_list,
                        game_balances_map,
                        number_state,
                        provider_threshold,
                        txn_id,
                        poller_stop_event,
                    )
            except asyncio.CancelledError:
                break
            except Exception:
                pass

            now = time.time()

            for game_key, track in list(active_requests_tracker.items()):
                if number_state is not None and number_state.get("number_completed"):
                    break
                if not track["background_mode"] or track["completed"]:
                    continue

                if now >= track["background_expiry"]:
                    has_received_otp = track.get("otp_received", False)

                    try:
                        await spyeye_client.cancel_request(
                            track.get("app_session") or session,
                            track["api_name"],
                            track["request_id"],
                        )
                    except Exception:
                        pass
                    if track.get("app_session") is not None and not track["app_session"].closed:
                        try:
                            await track["app_session"].close()
                        except Exception:
                            pass

                    await terminate_gateway_order_async(
                        txn_id,
                        otp_received=has_received_otp,
                        phone=phone,
                        force_cancel=not has_received_otp,
                    )

                    track["completed"] = True

                    async with globals.background_lock:
                        globals.background_active_tasks = max(
                            0, globals.background_active_tasks - 1
                        )

                    active_requests_tracker.pop(game_key, None)
                    async with globals.tracker_lock:
                        globals.global_active_requests_tracker.pop(
                            f"{phone}_{game_key}", None
                        )

                    await update_live_status(
                        phone, "Background Timeout (Safely Handled)"
                    )

            try:
                await asyncio.wait_for(poller_stop_event.wait(), timeout=2.0)
            except asyncio.TimeoutError:
                pass
