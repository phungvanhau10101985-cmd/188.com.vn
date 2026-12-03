"""Mail hết credit phải nêu đúng dịch vụ, không gộp thành lỗi chung."""

from app.services.ai_run_alert import describe_ai_failure
from app.services.gemini_http import _ai_label
from app.services.image_localization_tool.error_handler import ErrorHandler, FatalDependencyError


OPENAI_CREDIT = (
    'HTTP 429 {"error":{"message":"You have no credits remaining. Add credits to continue.",'
    '"type":"insufficient_quota","code":"credit_balance_exhausted"}}'
)
GEMINI_CREDIT = (
    'HTTP 402 {"error":{"code":402,"message":"Your prepayment credits are depleted.",'
    '"status":"RESOURCE_EXHAUSTED"}}'
)


def test_read_timeout_is_a_slow_reply_not_silence():
    from requests.exceptions import ConnectionError, Timeout

    from app.services.gemini_http import is_slow_reply_error

    slow = ConnectionError("HTTPSConnectionPool(host='api.deepseek.com', port=443): Read timed out.")
    assert is_slow_reply_error(slow) is True
    assert is_slow_reply_error(Timeout("read timed out")) is True
    assert is_slow_reply_error(ConnectionError("Connection refused")) is False


def test_slow_deepseek_reply_does_not_pause(monkeypatch):
    from requests.exceptions import ConnectionError

    from app.services import deepseek_http as mod

    notes = []
    monkeypatch.setattr(mod, "_notify_deepseek_down", lambda detail: notes.append(detail))
    monkeypatch.setattr(mod.settings, "DEEPSEEK_API_KEY", "sk-test")
    monkeypatch.setattr(
        mod.requests,
        "post",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            ConnectionError("HTTPSConnectionPool(host='api.deepseek.com', port=443): Read timed out.")
        ),
    )

    try:
        mod.deepseek_chat_completions({"model": "deepseek-v4-flash", "messages": []})
    except ConnectionError:
        pass
    else:
        raise AssertionError("phải ném lại lỗi chậm")
    assert notes == []


def test_deepseek_silence_still_pauses(monkeypatch):
    from requests.exceptions import ConnectionError

    from app.services import deepseek_http as mod
    from app.services.ai_run_alert import AiApiStopped

    notes = []
    monkeypatch.setattr(mod, "_notify_deepseek_down", lambda detail: notes.append(detail))
    monkeypatch.setattr(mod.settings, "DEEPSEEK_API_KEY", "sk-test")
    monkeypatch.setattr(
        mod.requests,
        "post",
        lambda *args, **kwargs: (_ for _ in ()).throw(ConnectionError("Connection refused")),
    )

    try:
        mod.deepseek_chat_completions({"model": "deepseek-v4-flash", "messages": []})
    except AiApiStopped as exc:
        assert "Connection refused" in str(exc)
    else:
        raise AssertionError("phải khóa khi không trả lời")
    assert notes and "Connection refused" in notes[0]


def test_openai_image_url_is_named_gpt_image():
    assert _ai_label("https://api.openai.com/v1/images/edits") == "OpenAI GPT Image"
    assert _ai_label("https://api.openai.com/v1/chat/completions") == "OpenAI"


def test_openai_credit_is_not_a_generic_failure():
    info = describe_ai_failure("OpenAI GPT Image", OPENAI_CREDIT)
    assert info.kind == "credit"
    assert info.provider == "OpenAI GPT Image"
    assert info.headline == "OpenAI GPT Image hết credit"
    assert info.action == "Nạp credit cho OpenAI rồi chạy lại."
    assert info.sentence.startswith("You have no credits remaining.")


def test_gemini_prepay_is_credit_not_quota():
    info = describe_ai_failure("gemini-2.5-flash", GEMINI_CREDIT)
    assert info.kind == "credit"
    assert info.provider == "Gemini (gemini-2.5-flash)"
    assert info.headline == "Gemini (gemini-2.5-flash) hết credit"
    assert "quota" not in info.headline
    assert info.action == "Nạp credit cho Gemini rồi chạy lại."


def test_rate_limit_stays_quota_and_missing_key_stays_key():
    quota = describe_ai_failure("OpenAI", "HTTP 429 Too many requests")
    assert quota.kind == "quota"
    assert quota.provider == "OpenAI"
    assert "hết credit" not in quota.headline

    missing = describe_ai_failure("DeepSeek", "Thiếu DEEPSEEK_API_KEY.")
    assert missing.kind == "missing_key"
    assert missing.headline == "DeepSeek thiếu API key"

    vision = describe_ai_failure("Google Vision", "Cloud Vision API billing_disabled")
    assert vision.kind == "billing"
    assert vision.provider == "Google Vision"


def test_credit_email_names_provider(monkeypatch):
    from app.services import ai_run_alert as mod

    sent = {}

    def fake_send(to, subject, text, html=None, **kwargs):
        sent["to"] = to
        sent["subject"] = subject
        sent["text"] = text
        return True

    monkeypatch.setattr(mod.settings, "is_smtp_configured", lambda: True)
    monkeypatch.setattr(mod, "_recipients", lambda: ["admin@vp8.vn"])
    monkeypatch.setattr("app.services.email_service.send_email", fake_send)

    mod._deliver("OpenAI GPT Image", OPENAI_CREDIT)

    assert sent["subject"] == "[188.com.vn] OpenAI GPT Image hết credit"
    assert "Dịch vụ: OpenAI GPT Image" in sent["text"]
    assert "You have no credits remaining." in sent["text"]
    assert "Nạp credit cho OpenAI rồi chạy lại." in sent["text"]
    assert "API key, credit hoặc billing" not in sent["text"]
    assert "OCR/DeepSeek" not in sent["text"]


def test_deepseek_fatal_reports_deepseek(monkeypatch):
    notes = []
    monkeypatch.setattr(
        "app.services.ai_run_alert.notify_ai_down",
        lambda model, detail: notes.append((model, detail)),
    )
    handler = ErrorHandler("DeepSeek")

    def boom():
        raise RuntimeError("credit_balance_exhausted")

    try:
        handler.smart_retry(boom)
    except FatalDependencyError as exc:
        text = str(exc)
    else:
        raise AssertionError("phải dừng")

    assert notes and notes[0][0] == "DeepSeek"
    assert "DeepSeek" in text
    assert "Google Vision" not in text
