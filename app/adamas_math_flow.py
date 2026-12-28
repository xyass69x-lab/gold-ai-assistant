"""Production entrypoint: replace the cancelled NY Compression path with ADAMAS only.

The original YASS PRIME AI service is separate and is not imported or modified here.
"""
import asyncio
from datetime import datetime, timezone

from fastapi import BackgroundTasks, Request

from app import math_flow as core
from app.adamas_pivot import analyze_adamas_pivot, run_adamas_backtest
from app.adamas_context_engine import run_adamas_context_backtest
from app.adamas_topdown_engine import run_adamas_topdown_backtest
from app.precision_engine import run_report as run_precision_report
from app.structural_fixed_points_test import run_structural_fixed_points_test


def format_adamas_signal(s):
    side = "شراء 🟢" if s["side"] == "BUY" else "بيع 🔴"
    f = s["factors"]
    return (
        "🧮 YASS MATH FLOW — ADAMAS ONLY\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"الأصل: XAU/USD | الإطار: M30\nالاتجاه: {side}\n"
        f"الدخول المرجعي: {s['entry']:.3f}\nوقف الخسارة: {s['stop']:.3f}\n"
        f"TP1: {s['tp1']:.3f} (إغلاق 50%)\nTP2: {s['tp2']:.3f}\n"
        f"قوة توافق الشروط: {s['score']}/100 (ليست احتمال ربح)\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"هيكل السوق: {f['structure']} | BOS: {f['bos']}\n"
        f"سحب السيولة: {f['liquidity_sweep']}\n"
        f"Order Block: {f['order_block']} | FVG صاعد/هابط: {f['bull_fvg']}/{f['bear_fvg']}\n"
        f"Fibonacci 0.70–0.85: BUY {f['fib_70_85_buy']} / SELL {f['fib_70_85_sell']}\n"
        f"وقت الشمعة المغلقة UTC: {s['candle_at']}\n"
        "المصدر: Twelve Data XAU/USD Spot — OHLC M30. "
        "نماذج SMC تقديرات سعرية وليست دليلاً على أوامر بنكية فعلية.\n"
        "تنبيه: إشارة تحليلية وليست ضماناً للربح؛ التنفيذ يدوي."
    )


def evaluate_adamas_once():
    bars = core.fetch_bars()
    result = analyze_adamas_pivot(bars, min_score=78)
    last = bars[-1]
    core.STATE.update({
        "status": "running",
        "message": "محرك ADAMAS SMC فقط يعمل على M30",
        "last_check": core.now_iso(),
        "last_candle": datetime.fromtimestamp(last["timestamp"], timezone.utc).isoformat(),
        "price": last["close"],
        "score": result["score"] if result else None,
        "factors": result["factors"] if result else {},
    })
    if not result or not result.get("side"):
        core.STATE["message"] = "لا توجد فرصة ADAMAS مستوفية لحد التوافق حالياً"
        return None
    signal = {
        "side": result["side"], "entry": result["entry"], "stop": result["stop"],
        "tp1": result["tp1"], "tp2": result["tp2"], "score": result["score"],
        "factors": result["factors"], "candle_at": result["candle_at"],
    }
    if core.store_signal(signal):
        core.broadcast(format_adamas_signal(signal))
        core.STATE["message"] = "تم إصدار إشارة ADAMAS وإرسالها للمشتركين"
        return signal
    core.STATE["message"] = "تمت معالجة شمعة M30؛ لا تكرار للإشارة"
    return None


def adamas_backtest_job(chat_id):
    try:
        bars = core.fetch_backtest_bars()
        result = run_adamas_backtest(bars, min_score=78, cost_r=0.05)
        pf = result["profit_factor"]
        pf_text = f"{pf:.2f}" if pf is not None else "—"
        lines = [
            "🧪 YASS MATH FLOW — ADAMAS ONLY OOS",
            f"العينة المتاحة: {result['bars']} شمعة M30 | الهدف 20,000 | تقسيم زمني 70/30",
            "الدخول: افتتاح الشمعة التالية | SL: ATR 1.2 | TP1: 2R (50%) | TP2: 2.5R | التكلفة: 0.05R",
            f"الصفقات خارج العينة: {result['oos_trades']} | TP1 hit: {result['tp1_success']} | SL قبل TP1: {result['losses_before_tp1']}",
            f"BUY: {result['buy']} | SELL: {result['sell']}",
            f"صافي R: {result['net_r']:+.2f} | PF: {pf_text} | DD: {result['max_drawdown_r']:.2f}R",
            f"شموع OOS المفحوصة: {result.get('oos_candles_evaluated', 0)}",
            "فحص الشروط (عدد مرات تحقق كل شرط):",
            "BUY: " + " | ".join(f"{k}={v}" for k,v in result.get("condition_pass_counts", {}).get("BUY", {}).items()),
            "SELL: " + " | ".join(f"{k}={v}" for k,v in result.get("condition_pass_counts", {}).get("SELL", {}).items()),
            "درجات التوافق (من 6): " + " | ".join(f"{k}={v}" for k,v in result.get("score_buckets", {}).items()),
            "ملاحظة: ADAMAS فقط دون Pivot/Camarilla؛ محاكاة OHLC محافظة؛ عند لمس الوقف والهدف في الشمعة نفسها يُحتسب الوقف أولاً. النتائج لا تثبت ربحاً مستقبلياً.",
        ]
        core.send(chat_id, "\n".join(lines))
    except Exception as exc:
        try:
            core.send(chat_id, "تعذر إكمال اختبار ADAMAS: " + str(exc)[:250])
        except Exception:
            pass


def adamas_brain_backtest_job(chat_id):
    try:
        bars = core.fetch_adamas_brain_bars(target_bars=5000)
        result = run_adamas_context_backtest(bars, cost_r=0.05, max_hold=24)
        pf = result["profit_factor"]
        pf_text = f"{pf:.2f}" if pf is not None else "—"
        phases = result.get("phase_counts", {})
        phase_text = " | ".join(f"{k}={v}" for k, v in phases.items()) or "لا توجد مراحل مسجلة"
        lines = [
            "🧠 ADAMAS BRAIN — EXPERIMENTAL OOS",
            f"العينة: {result['bars']} شمعة M30 | الهدف 5,000 | تقسيم زمني 70/30",
            "قواعد ADAMAS: HTF/MTF/LTF + VIDM/IDMT + سيولة + BOS/اندفاع + POI/OB/IMB/FIBO 0.70–0.85/FZ/BB/MB/RJB",
            "IFC وBCD محسوبتان كسمات شموع OHLC تقريبية فقط؛ لا تثبتان تمويلاً بنكياً أو خبراً. بعض مناطق BB/MB/FZ/RJB تقريبية وتحتاج تحققاً بصرياً.",
            "الدخول: افتتاح الشمعة التالية | SL: ATR 1.2 | TP1: 2R (50%) | TP2: 2.5R | التكلفة: 0.05R | أقصى احتفاظ: 24 شمعة",
            f"صفقات OOS: {result['oos_trades']} | TP1 hit: {result['tp1_success']} | SL قبل TP1: {result['losses_before_tp1']}",
            f"BUY: {result['buy']} | SELL: {result['sell']}",
            f"صافي R: {result['net_r']:+.2f} | PF: {pf_text} | Max DD: {result['max_drawdown_r']:.2f}R",
            f"شموع OOS المفحوصة: {result['oos_candles_evaluated']}",
            "توزيع مراحل المحرك: " + phase_text,
            "أسباب تعارض الهيكل: " + (" | ".join(f"{k}={v}" for k, v in result.get("structure_conflict_reasons", {}).items()) or "لا يوجد"),
            "أسباب رفض BOS/الاندفاع: " + (" | ".join(f"{k}={v}" for k, v in result.get("bos_rejection_reasons", {}).items()) or "لا يوجد"),
            "عدد تحقق الأدلة في صفقات OOS: " + " | ".join(f"{k}={v}" for k, v in result.get("evidence_pass_counts", {}).items()),
            "تفصيل توافق الفريمات في صفقات OOS: " + " | ".join(
                f"{k}={v}" for k, v in result.get("timeframe_alignment_counts", {}).items()
            ),
            "اتجاه كل فريم داخل الصفقات (BUY/SELL/NEUTRAL): " + " | ".join(
                f"{frame}[B={values.get('BUY',0)},S={values.get('SELL',0)},N={values.get('NEUTRAL',0)}]"
                for frame, values in result.get("timeframe_bias_counts", {}).items()
            ),
            f"حجم البيانات: M30={result['bars']} | M15={result.get('m15_bars',0)} | M5={result.get('m5_bars',0)}",
            f"فجوات M30={result.get('m30_gap_count',0)}",
        ]
        for n, trade in enumerate(result.get("trades", []), 1):
            entry_time = datetime.fromtimestamp(trade["entry_time"], timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
            exit_time = datetime.fromtimestamp(trade["exit_time"], timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
            lines.append(
                f"صفقة {n}: {trade['side']} | دخول {trade['entry']:.3f} | SL {trade['stop']:.3f} | "
                f"TP1 {trade['tp1']:.3f} | TP2 {trade['tp2']:.3f} | خروج {trade['exit_price']:.3f} | "
                f"النتيجة {trade['outcome']} | {trade['net_r']:+.2f}R | TP1={'نعم' if trade['tp1_hit'] else 'لا'} | "
                f"{entry_time} → {exit_time}"
            )
        lines.append("هذه نتيجة بحثية مستقلة وليست إشارات حية. التحليل مبني على OHLC proxies ولا يثبت تدفقاً مؤسسياً فعلياً أو أوامر بنكية. لا تعتمد قبل مراجعة العينة والنتائج.")
        core.send(chat_id, "\n".join(lines))
    except Exception as exc:
        try:
            core.send(chat_id, "🧠 ADAMAS BRAIN — تعذر إكمال الاختبار: " + str(exc)[:250])
        except Exception:
            pass




def structural_fixed_points_test_job(chat_id):
    """Independent fixed-dollar-points test; does not touch live signal rules."""
    try:
        bars = core.fetch_backtest_bars()
        result = run_structural_fixed_points_test(bars)
        def fmt(stats):
            pf = stats["profit_factor"]
            pf_text = f"{pf:.2f}" if pf is not None else "—"
            return (
                f"صفقات={stats['trades']} | موجبة={stats['positive_trades']} | سالبة={stats['negative_trades']}\\n"
                f"TP1={stats['tp1_hit']} | TP2={stats['tp2_hit']} | TP3={stats['tp3_hit']}\\n"
                f"Net={stats['net_usd']:+.2f}$ ({stats['net_r']:+.2f}R) | PF={pf_text} | "
                f"DD={stats['max_drawdown_usd']:.2f}$ | BUY={stats['buy']} | SELL={stats['sell']}"
            )
        lines = [
            "🧪 STRUCTURAL BREAKOUT RETEST — FIXED POINTS (RESEARCH ONLY)",
            f"XAU/USD M30 | العينة: {result['bars']} شمعة | Train: {result['train_bars']} | OOS: {result['oos_bars']}",
            "SL ثابت $12 | TP1 $10 | TP2 $15 | TP3 $25 | كل هدف ثلث الصفقة | لا تحريك للوقف",
            "الدخول افتتاح الشمعة التالية | أقصى احتفاظ 24 شمعة | فحص محافظ: الوقف أولاً إذا لمس الوقف والهدف في الشمعة نفسها",
            "FULL: " + fmt(result["full"]),
            "TRAIN: " + fmt(result["train"]),
            "OUT-OF-SAMPLE: " + fmt(result["oos"]),
            "تنبيه: لا تشمل العينة السبريد أو الانزلاق أو العمولة؛ لذلك ليست نتيجة تكلفة تنفيذ Exness فعلية.",
            "تفاصيل صفقات OOS:"
        ]
        for n, trade in enumerate(result["oos_trades"], 1):
            hit = "/".join("✓" if x else "—" for x in trade["hit"])
            lines.append(
                f"{n}. {trade['side']} | {trade['entry_time']} → {trade['exit_time']} | "
                f"Entry {trade['entry']:.3f} | SL {trade['stop']:.3f} | "
                f"TP1/2/3 {trade['targets'][0]:.3f}/{trade['targets'][1]:.3f}/{trade['targets'][2]:.3f} | "
                f"{hit} | {trade['exit']} | {trade['pnl_usd']:+.2f}$"
            )
        message = "\\n".join(lines)
        for start in range(0, len(message), 3900):
            core.send(chat_id, message[start:start + 3900])
    except Exception as exc:
        try:
            core.send(chat_id, "🧪 STRUCTURAL FIXED POINTS — تعذر إكمال الاختبار: " + str(exc)[:250])
        except Exception:
            pass


def precision_test_job(chat_id):
    """Run the independent Precision research report inside the existing bot."""
    try:
        report = run_precision_report()
        if len(report) <= 3900:
            core.send(chat_id, report)
        else:
            for start in range(0, len(report), 3900):
                core.send(chat_id, report[start:start + 3900])
    except Exception as exc:
        try:
            core.send(chat_id, "🧪 PRECISION TEST — تعذر إكمال الاختبار: " + str(exc)[:250])
        except Exception:
            pass


def adamas_topdown_backtest_job(chat_id):
    """Independent W1-to-M5 research run; never changes live signal generation."""
    try:
        bars = core.fetch_adamas_brain_bars(target_bars=5000)
        m15 = core.fetch_adamas_timeframe_bars("15min", 900, target_bars=10000)
        m5 = core.fetch_adamas_timeframe_bars("5min", 300, target_bars=10000)
        common_start = max(m15[0]["timestamp"], m5[0]["timestamp"])
        common_end = min(m15[-1]["timestamp"] + 900, m5[-1]["timestamp"] + 300)
        bars = [b for b in bars if common_start <= b["timestamp"] and b["timestamp"] + 1800 <= common_end]
        m15 = [b for b in m15 if common_start <= b["timestamp"] and b["timestamp"] + 900 <= common_end]
        m5 = [b for b in m5 if common_start <= b["timestamp"] and b["timestamp"] + 300 <= common_end]
        if len(bars) < 1000:
            raise RuntimeError(f"فترة التداخل بين M30/M15/M5 قصيرة: {len(bars)} شمعة M30 فقط")
        result = run_adamas_topdown_backtest(bars, m15, m5, cost_r=0.05, max_hold=24)
        pf = result["profit_factor"]
        pf_text = f"{pf:.2f}" if pf is not None else "—"
        phases = result.get("phase_counts", {})
        phase_text = " | ".join(f"{k}={v}" for k, v in phases.items()) or "لا توجد مراحل"
        bias_lines = []
        for frame, values in result.get("timeframe_bias_counts", {}).items():
            bias_lines.append(
                f"{frame}: BUY={values.get('BUY',0)} | SELL={values.get('SELL',0)} | NEUTRAL={values.get('NEUTRAL',0)}"
            )
        lines = [
            "🧭 ADAMAS TOP-DOWN BRAIN — EXPERIMENTAL OOS",
            f"العينة: {result['bars']} شمعة M30 | تقسيم زمني 70/30 | شموع OOS: {result['oos_candles_evaluated']}",
            "المنهج: W1 يحدد الاتجاه؛ D1/H4/H1/M15/M5 أدلة تأكيد مرنة وليست بوابات متسلسلة؛ M30 ADAMAS يحدد فرصة واحدة، وM15/M5 يساعدان في توقيت الدخول. بيانات M15/M5 أصلية.",
            "القاعدة: لا يلغي فريم محايد أو مخالف وحده الفرصة؛ يلزم صافي تأكيد موجب من الفريمات، مع تأكيد واحد على الأقل من M15/M5، وتطابق فرصة M30 مع اتجاه W1.",
            "الدخول: افتتاح الشمعة التالية | SL ATR 1.2 | TP1 2R (50%) | TP2 2.5R | تكلفة 0.05R | أقصى احتفاظ 24 شمعة",
            f"صفقات OOS: {result['oos_trades']} | TP1 hit: {result['tp1_success']} | SL قبل TP1: {result['losses_before_tp1']}",
            f"BUY: {result['buy']} | SELL: {result['sell']}",
            f"صافي R: {result['net_r']:+.2f} | PF: {pf_text} | Max DD: {result['max_drawdown_r']:.2f}R",
            "اتجاهات الفريمات خلال فحوص OOS:",
            *bias_lines,
            "مراحل المحرك: " + phase_text,
            "التعارضات مع اتجاه W1: " + (" | ".join(f"{k}={v}" for k,v in result.get("topdown_conflicts", {}).items()) or "لا يوجد"),
            f"فجوات بيانات M30: {result.get('m30_gap_count',0)}",
        ]
        for n, trade in enumerate(result.get("trades", []), 1):
            entry_time = datetime.fromtimestamp(trade["entry_time"], timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
            exit_time = datetime.fromtimestamp(trade["exit_time"], timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
            biases = trade.get("timeframe_biases", {})
            lines.append(
                f"صفقة {n}: {trade['side']} | W1 {biases.get('w1')} D1 {biases.get('d1')} "
                f"H4 {biases.get('h4')} H1 {biases.get('h1')} | دخول {trade['entry']:.3f} "
                f"| SL {trade['stop']:.3f} | TP1 {trade['tp1']:.3f} | TP2 {trade['tp2']:.3f} "
                f"| خروج {trade['exit_price']:.3f} | {trade['outcome']} | {trade['net_r']:+.2f}R "
                f"| TP1={'نعم' if trade['tp1_hit'] else 'لا'} | {entry_time} → {exit_time}"
            )
        lines.append(
            "اختبار بحثي مستقل مبني على OHLC فقط؛ لا يثبت تدفقات مؤسسية أو أوامر بنكية. "
            "لا يغير إشارات YASS MATH FLOW الحية، ولا يعتمد قبل مراجعة النتائج."
        )
        message = "\n".join(lines)
        if len(message) <= 3900:
            core.send(chat_id, message)
        else:
            for start in range(0, len(message), 3900):
                core.send(chat_id, message[start:start + 3900])
    except Exception as exc:
        try:
            core.send(chat_id, "🧭 ADAMAS TOP-DOWN — تعذر إكمال الاختبار: " + str(exc)[:250])
        except Exception:
            pass


# Patch only the MATH FLOW app's active decision function. YASS PRIME AI is untouched.
core.evaluate_once = evaluate_adamas_once
core.format_signal = format_adamas_signal

_original_setup_telegram = core.setup_telegram
async def setup_adamas_telegram():
    await _original_setup_telegram()
    try:
        core.tg("setMyCommands", {"commands": [
            {"command": "start", "description": "تشغيل وربط البوت"},
            {"command": "help", "description": "شرح البوت والأوامر"},
            {"command": "status", "description": "حالة محرك ADAMAS"},
            {"command": "signal", "description": "آخر فرصة ADAMAS"},
            {"command": "math", "description": "تفاصيل شروط ADAMAS"},
            {"command": "results", "description": "ملخص الإشارات المسجلة"},
            {"command": "history", "description": "آخر الإشارات"},
            {"command": "backtest", "description": "اختبار ADAMAS فقط خارج العينة"},
            {"command": "brainbacktest", "description": "اختبار ADAMAS BRAIN البحثي"},
            {"command": "topdownbacktest", "description": "اختبار تأكيدات الفريمات ودخول واحد"},
            {"command": "structural_fixed_test", "description": "اختبار Structural بالنقاط الثابتة"},
            {"command": "precision_test", "description": "اختبار YASS Precision البحثي"},
            {"command": "testalert", "description": "اختبار وصول التنبيه"},
        ]})
    except Exception as exc:
        core.STATE["telegram_commands_error"] = str(exc)[:160]

core.setup_telegram = setup_adamas_telegram

# Route the existing Telegram /backtest command to the new model, not the cancelled NY model.
for route in core.app.routes:
    if getattr(route, "path", None) == "/telegram/webhook" and hasattr(route, "dependant"):
        _original_webhook = route.endpoint
        async def adamas_webhook(request: Request, background_tasks: BackgroundTasks):
            try:
                update = await request.json()
                message = update.get("message") or {}
                chat_id = str((message.get("chat") or {}).get("id", ""))
                command = str(message.get("text", "")).strip().split()
                cmd = command[0].split("@")[0].lower() if command else ""
                if chat_id and cmd == "/structural_fixed_test":
                    background_tasks.add_task(structural_fixed_points_test_job, chat_id)
                    core.send(chat_id, "🧪 بدأ اختبار Structural Breakout Retest بإعدادات النقاط الثابتة. اختبار بحثي مستقل لا يغيّر إشارات البوت الحية.")
                    return {"ok": True}
                if chat_id and cmd == "/precision_test":
                    background_tasks.add_task(precision_test_job, chat_id)
                    core.send(chat_id, "🧪 بدأ اختبار YASS Precision — بحث مستقل لا يغيّر إشارات ADAMAS الحية. سأرسل التقرير عند اكتماله.")
                    return {"ok": True}
                if chat_id and cmd == "/brainbacktest":
                    background_tasks.add_task(adamas_brain_backtest_job, chat_id)
                    core.send(chat_id, "🧠 بدأ اختبار ADAMAS BRAIN — EXPERIMENTAL على عينة M30 مع تقسيم زمني 70/30. سأرسل التقرير عند اكتماله.")
                    return {"ok": True}
                if chat_id and cmd == "/topdownbacktest":
                    background_tasks.add_task(adamas_topdown_backtest_job, chat_id)
                    core.send(chat_id, "🧭 بدأ اختبار ADAMAS TOP-DOWN من W1 إلى M30 على عينة 5,000 شمعة. هذا اختبار بحثي مستقل ولا يغير الإشارات الحية.")
                    return {"ok": True}
                if chat_id and cmd == "/backtest":
                    background_tasks.add_task(adamas_backtest_job, chat_id)
                    core.send(chat_id, "بدأ اختبار ADAMAS فقط خارج العينة 🧪 سأرسل النتائج هنا عند اكتماله.")
                    return {"ok": True}
                if chat_id and cmd == "/help":
                    core.send(chat_id, "🧮 YASS MATH FLOW — ADAMAS ONLY\n/start ربط البوت\n/status حالة المحرك\n/signal آخر إشارة\n/math تفاصيل الشروط\n/results ملخص الإشارات\n/history آخر الإشارات\n/backtest اختبار ADAMAS فقط خارج العينة\n/brainbacktest اختبار ADAMAS BRAIN الحالي\n/topdownbacktest اختبار تأكيدات الفريمات ودخول واحد\n/precision_test اختبار YASS Precision البحثي\n/testalert اختبار التنبيه\nالإشارات تحليلية للذهب XAU/USD على M30، والتنفيذ يدوي.")
                    return {"ok": True}
            except Exception:
                pass
            return await _original_webhook(request, background_tasks)
        route.endpoint = adamas_webhook
        route.dependant.call = adamas_webhook
        break

app = core.app
