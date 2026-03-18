import logging
import json
import re
from datetime import date, datetime
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

import requests

from orca import ChatHistoryHelper, ChatMessage, OrcaHandler, Variables, create_agent_app

logger = logging.getLogger(__name__)

# The backend DB schema requires a non-null `model` column for conversation persistence.
# Orca's default response payload doesn't set it, so we patch it locally.
DEFAULT_ORCA_MODEL = "gpt-4o-mini"


class PatchedOrcaHandler(OrcaHandler):
    """OrcaHandler that always includes a non-null `model` in backend payloads."""

    def _model_value(self, data: Any) -> str:
        model = getattr(data, "model", None)
        if isinstance(model, str) and model.strip():
            return model.strip()
        return DEFAULT_ORCA_MODEL

    def _complete_response(self, data: Any, full_response: str, usage_info: Any, file_url: Optional[str]) -> None:
        if self._should_stream(data):
            if not self.dev_mode and hasattr(data, "stream_url") and hasattr(data, "stream_token"):
                self.update_centrifugo_config(data.stream_url, data.stream_token)
            self._stream_client.send_completion(data.channel, data.response_uuid, data.thread_id, full_response)

        backend_data = self._response_builder.build_complete_response(
            data.response_uuid, data.thread_id, full_response, usage_info, file_url
        )
        backend_data["conversation_id"] = data.conversation_id
        backend_data["model"] = self._model_value(data)

        if self.dev_mode and (not hasattr(data, "url") or not data.url):
            return

        if hasattr(data, "url") and data.url:
            self._send_to_backend(data, backend_data)

    def _persist_error(
        self,
        data: Any,
        error_message: str,
        trace: Optional[str],
        exception: Optional[Exception],
    ) -> None:
        error_response = self._error_handler.handle_error(data, error_message, trace, exception)
        error_response["model"] = self._model_value(data)

        headers = getattr(data, "headers", {})

        # Send to main API
        try:
            self._api_client.post(data.url, error_response, headers=headers)
        except Exception as e:
            logger.error(f"Error persistence failed: {e}")

        # Send to logging API
        try:
            parsed = urlparse(data.url)
            log_url = f"{parsed.scheme}://{parsed.netloc}/api/internal/v1/logs"
            trace_info = self._error_handler.extract_trace(trace, exception)
            log_payload = self._error_handler.create_log_payload(
                error_message,
                trace_info,
                data.response_uuid,
                data.conversation_id,
                data.thread_id,
                data.channel,
            )
            self._api_client.post(log_url, log_payload, headers=headers)
        except Exception as e:
            logger.error(f"Error logging failed: {e}")


def _as_user_texts(data: ChatMessage) -> List[str]:
    # `chat_history` is typically chronological; append the current message last.
    texts: List[str] = []
    def _normalize(s: str) -> str:
        # Normalize common Unicode punctuation to ASCII equivalents.
        return s.replace("\u2013", "-").replace("\u2019", "'")

    try:
        history = ChatHistoryHelper(data.chat_history)
        # Only take user inputs to avoid contaminating extraction with our own questions.
        for content in history.get_user_messages():
            if content:
                texts.append(_normalize(str(content)))
    except Exception:
        for item in data.chat_history or []:
            if not isinstance(item, dict):
                continue
            if item.get("role") != "user":
                continue
            content = item.get("content") or item.get("message") or item.get("text")
            if content:
                texts.append(_normalize(str(content)))

    if data.message:
        texts.append(_normalize(str(data.message)))
    return texts


_MONTHS = {
    "jan": 1,
    "january": 1,
    "feb": 2,
    "february": 2,
    "mar": 3,
    "march": 3,
    "apr": 4,
    "april": 4,
    "may": 5,
    "jun": 6,
    "june": 6,
    "jul": 7,
    "july": 7,
    "aug": 8,
    "august": 8,
    "sep": 9,
    "sept": 9,
    "september": 9,
    "oct": 10,
    "october": 10,
    "nov": 11,
    "november": 11,
    "dec": 12,
    "december": 12,
}


def _parse_destination(texts: List[str]) -> Optional[str]:
    patterns = [
        re.compile(r"(?i)\b(?:to|going to|travel to|fly to|destination)\b\s*[:\-]?\s*([A-Za-z][A-Za-z\s\.\-']{2,})"),
        re.compile(r"(?i)\b(?:in|toward)\s+([A-Za-z][A-Za-z\s\.\-']{2,})\b"),
    ]

    value: Optional[str] = None
    stop_words = re.compile(r"(?i)\s+(on|at|for|with|under|up to|max|between|budget|budget:)\b.*$")

    for t in texts:
        for pat in patterns:
            m = pat.search(t or "")
            if not m:
                continue
            candidate = (m.group(1) or "").strip()
            candidate = stop_words.sub("", candidate).strip(" ,.-")
            if candidate:
                value = candidate
    return value


def _parse_destination_last_word(texts: List[str]) -> Optional[str]:
    """
    Best-effort destination fallback when user doesn't include "to/going to".
    Example: "12-05 to 20-05 200 euros Venice" -> "Venice"
    """
    forbidden = {
        "budget",
        "euros",
        "euro",
        "dollars",
        "dollar",
        "usd",
        "pounds",
        "pound",
        "gbp",
        "under",
        "max",
        "upto",
        "to",
        "from",
        "travel",
        "fly",
        "destination",
    }

    for t in reversed(texts):
        if not t:
            continue
        # Remove date fragments and numbers; then pick the last remaining alpha-ish chunk.
        cleaned = re.sub(r"\b\d{1,2}-\d{1,2}\b", " ", t)
        cleaned = re.sub(r"\b\d{4}-\d{2}-\d{2}\b", " ", cleaned)
        cleaned = re.sub(r"\$\s*\d+(?:\.\d+)?", " ", cleaned)
        cleaned = re.sub(r"\b\d+(?:\.\d+)?\b", " ", cleaned)
        cleaned = re.sub(r"(?i)\beuros?\b", " ", cleaned)
        cleaned = re.sub(r"(?i)\bdollars?\b", " ", cleaned)
        cleaned = re.sub(r"(?i)\bpounds?\b", " ", cleaned)

        chunks = re.findall(r"[A-Za-z][A-Za-z\s\.\-']{1,}", cleaned)
        for c in reversed(chunks):
            cand = c.strip(" ,.-")
            if not cand:
                continue
            last_token = cand.split()[-1].strip().strip(" ,.-")
            if not last_token:
                continue
            last_word_lower = last_token.lower()
            if last_word_lower in forbidden:
                continue
            # Avoid returning tiny fragments.
            if len(cand) < 3:
                continue
            return last_token
    return None


def _month_to_num(month_token: str) -> Optional[int]:
    key = (month_token or "").strip().lower()[:9]
    return _MONTHS.get(key)


def _parse_dates(texts: List[str]) -> Optional[str]:
    now = datetime.utcnow().date()
    year = now.year

    iso_range = re.compile(r"\b(\d{4}-\d{2}-\d{2})\s*(?:to|-)\s*(\d{4}-\d{2}-\d{2})\b")
    iso_single = re.compile(r"\b(\d{4}-\d{2}-\d{2})\b")

    # Support common demo formats like: "12-05 to 17-05" (dd-mm)
    ddmmyy_range = re.compile(
        r"\b(\d{1,2})-(\d{1,2})\s*(?:to|-)\s*(\d{1,2})-(\d{1,2})\b"
    )
    ddmmyy_single = re.compile(r"\b(\d{1,2})-(\d{1,2})\b")

    month_range_same_month = re.compile(r"(?i)\b([A-Za-z]{3,9})\s+(\d{1,2})\s*(?:-|to)\s*(\d{1,2})\b")
    month_range_cross_month = re.compile(
        r"(?i)\b([A-Za-z]{3,9})\s+(\d{1,2})\s*(?:-|to)\s*([A-Za-z]{3,9})\s+(\d{1,2})\b"
    )
    month_day_only = re.compile(r"(?i)\b([A-Za-z]{3,9})\s+(\d{1,2})\b")

    for t in reversed(texts):
        if not t:
            continue

        m = iso_range.search(t)
        if m:
            return f"{m.group(1)} to {m.group(2)}"

        m = ddmmyy_range.search(t)
        if m:
            # Interpret as dd-mm (day-month)
            d1 = int(m.group(1))
            mon1 = int(m.group(2))
            d2 = int(m.group(3))
            mon2 = int(m.group(4))
            if 1 <= mon1 <= 12 and 1 <= mon2 <= 12 and 1 <= d1 <= 31 and 1 <= d2 <= 31:
                start = date(year, mon1, d1)
                end = date(year, mon2, d2)
                if end < start:
                    end = date(year + 1, mon2, d2)
                return f"{start.isoformat()} to {end.isoformat()}"

        m = month_range_cross_month.search(t)
        if m:
            m1 = _month_to_num(m.group(1))
            m2 = _month_to_num(m.group(3))
            if m1 and m2:
                d1 = date(year, m1, int(m.group(2)))
                d2 = date(year, m2, int(m.group(4)))
                if d2 < d1:
                    d2 = date(year + 1, m2, int(m.group(4)))
                return f"{d1.isoformat()} to {d2.isoformat()}"

        m = month_range_same_month.search(t)
        if m:
            m1 = _month_to_num(m.group(1))
            if m1:
                d1 = date(year, m1, int(m.group(2)))
                d2 = date(year, m1, int(m.group(3)))
                if d2 < d1:
                    d2 = date(year + 1, m1, int(m.group(3)))
                return f"{d1.isoformat()} to {d2.isoformat()}"

        m = iso_single.search(t)
        if m:
            return m.group(1)

        m = ddmmyy_single.search(t)
        if m:
            d = int(m.group(1))
            mon = int(m.group(2))
            if 1 <= mon <= 12 and 1 <= d <= 31:
                return date(year, mon, d).isoformat()

        m = month_day_only.search(t)
        if m:
            m1 = _month_to_num(m.group(1))
            if m1:
                d1 = date(year, m1, int(m.group(2)))
                return d1.isoformat()

    return None


def _parse_budget(texts: List[str]) -> Optional[str]:
    def _currency_prefix_from_text(t: str) -> Optional[str]:
        if not t:
            return None
        if re.search(r"(?i)\beuros?\b", t):
            return "EUR"
        if re.search(r"(?i)\bpounds?\b", t):
            return "GBP"
        if "$" in t or re.search(r"(?i)\bdollars?\b", t):
            return "$"
        return None

    between = re.compile(
        r"(?i)\bbetween\s*\$?\s*([0-9]+(?:\.[0-9]+)?)\s*(?:and|-)\s*\$?\s*([0-9]+(?:\.[0-9]+)?)\b"
    )
    under_or_upto = re.compile(r"(?i)\b(?:under|up to|max|no more than)\s*\$?\s*([0-9]+(?:\.[0-9]+)?)\b")
    budget_word = re.compile(r"(?i)\b(?:budget)\s*\$?\s*([0-9]+(?:\.[0-9]+)?)\b")
    amount_symbol = re.compile(r"([$])\s*([0-9]+(?:\.[0-9]+)?)")
    amount_word = re.compile(r"(?i)\b([0-9]+(?:\.[0-9]+)?)\s*(euros?|euro|dollars?|usd|pounds?|gbp)\b")

    value: Optional[str] = None
    def _format_amount(currency: str, amount: str) -> str:
        # Keep ASCII only; use currency labels for non-$.
        if currency == "$":
            return f"${amount}"
        if currency == "EUR":
            return f"{amount} EUR"
        if currency == "GBP":
            return f"{amount} GBP"
        return f"{amount} {currency}"

    for t in reversed(texts):
        if not t:
            continue

        prefix = _currency_prefix_from_text(t) or "$"

        m = between.search(t)
        if m:
            value = f"{_format_amount(prefix, m.group(1))}-{_format_amount(prefix, m.group(2))}"
            continue
        m = under_or_upto.search(t)
        if m:
            value = f"under {_format_amount(prefix, m.group(1))}"
            continue
        m = budget_word.search(t)
        if m:
            value = _format_amount(prefix, m.group(1))
            continue

        m = amount_symbol.search(t)
        if m:
            value = f"{m.group(1)}{m.group(2)}"
            continue

        m = amount_word.search(t)
        if m:
            amount = m.group(1)
            unit = m.group(2).lower()
            cur = "EUR" if "eur" in unit else ("GBP" if "pound" in unit or "gbp" in unit else "$")
            value = _format_amount(cur, amount)
            continue
    return value


def _extract_request_fields(data: ChatMessage) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    texts = _as_user_texts(data)

    # 1) Try OpenAI to extract structured fields robustly.
    try:
        variables = Variables(data.variables)
        openai_key = variables.get("OPENAI_API_KEY") or variables.get("OPENAI_KEY")
        if openai_key:
            extracted = _extract_request_fields_openai(texts=texts, openai_key=openai_key)
            if extracted:
                destination, dates, budget = extracted
                # Sanitize obviously-wrong destination outputs like "go".
                destination = _sanitize_destination(destination)

                # If any field is missing/weak, fill it from regex heuristics.
                if destination is None:
                    destination = _parse_destination(texts) or _parse_destination_last_word(texts)
                if dates is None:
                    dates = _parse_dates(texts)
                if budget is None:
                    budget = _parse_budget(texts)

                return destination, dates, budget
    except Exception:
        # Fallback to regex heuristics.
        logger.exception("OpenAI extraction failed; falling back to regex.")

    # 2) Regex fallback.
    destination = _parse_destination(texts)
    if not destination:
        destination = _parse_destination_last_word(texts)
    dates = _parse_dates(texts)
    budget = _parse_budget(texts)
    return destination, dates, budget


def _sanitize_destination(destination: Optional[str]) -> Optional[str]:
    """
    Prevent calling providers with a bogus destination like "go".
    """
    if not destination:
        return None
    d = destination.strip()
    if not d:
        return None

    low = d.lower()
    if low in {"go", "to"}:
        return None
    # Very short fragments are usually not a city.
    if len(d) <= 2:
        return None
    return d


def _extract_request_fields_openai(texts: List[str], openai_key: str) -> Optional[Tuple[Optional[str], Optional[str], Optional[str]]]:
    """
    Extract destination/dates/budget using OpenAI.
    Returns (destination, dates, budget) where each can be None if missing.
    """
    extraction_input = "\n".join(texts[-20:]) if texts else ""

    system_prompt = (
        "You are a travel assistant that extracts structured fields from a user's messages.\n"
        "Return ONLY valid JSON.\n"
        "If a field is missing, set it to null.\n"
        "Rules:\n"
        "- destination: city/airport/region the user wants to fly to.\n"
        "- dates: keep the user's date range format (e.g., '12-05 to 17-05' or '2026-03-15 to 2026-03-17').\n"
        "- budget: include currency if present (e.g., '200 euros', 'under $500').\n"
    )

    user_prompt = (
        "Extract these fields from the following text:\n"
        f"{extraction_input}\n\n"
        "JSON schema:\n"
        "{\n"
        '  "destination": string|null,\n'
        '  "dates": string|null,\n'
        '  "budget": string|null\n'
        "}\n"
    )

    url = "https://api.openai.com/v1/chat/completions"
    payload = {
        "model": DEFAULT_ORCA_MODEL,
        "temperature": 0,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        # Ask OpenAI to return a JSON object.
        "response_format": {"type": "json_object"},
    }

    headers = {
        "Authorization": f"Bearer {openai_key}",
        "Content-Type": "application/json",
    }

    resp = requests.post(url, headers=headers, json=payload, timeout=30)
    resp.raise_for_status()
    data = resp.json()

    content = data.get("choices", [{}])[0].get("message", {}).get("content")
    if not content:
        return None

    try:
        parsed = json.loads(content)
    except json.JSONDecodeError:
        # Try to salvage JSON if the model added text (shouldn't happen with response_format).
        start = content.find("{")
        end = content.rfind("}")
        if start != -1 and end != -1 and end > start:
            parsed = json.loads(content[start : end + 1])
        else:
            return None

    destination = parsed.get("destination")
    dates = parsed.get("dates")
    budget = parsed.get("budget")

    return destination, dates, budget


def _find_provider_slug(session: Any, provider_name_fragment: str) -> Optional[str]:
    fragment = (provider_name_fragment or "").lower().strip()
    if not fragment:
        return None

    for agent in session.available_agents:
        name = getattr(agent, "name", "") or ""
        slug = getattr(agent, "slug", "") or ""
        desc = getattr(agent, "description", "") or ""
        haystack = f"{name} {desc} {slug}".lower()

        # 1) Prefer exact (or near-exact) substring match on provided fragment.
        if fragment in name.lower() or fragment in haystack:
            return slug

        # 2) Fallback: match key parts like "skymock" + "team <n>".
        # Example fragment: "SkyMock Air Flight Provider TEAM 4"
        team_match = re.search(r"team\s*(\d+)", fragment)
        if "skymock" in haystack and team_match:
            team_num = team_match.group(1)
            if re.search(rf"team\s*{team_num}\b", haystack):
                return slug

    return None


def _format_missing_question(missing: List[str]) -> str:
    if not missing:
        return ""
    # Provide a concrete format to stop the bot from looping.
    examples = []
    if "when you want to travel (dates)" in missing:
        examples.append("dates like `12-05 to 17-05` (dd-mm) or `2026-03-15 to 2026-03-17`")
    if "your budget (rough is fine)" in missing:
        examples.append("budget like `200 euros` or `under $500`")

    hint = ""
    if examples:
        hint = " Example: " + " and ".join(examples) + "."

    return "Quick question: please tell me " + ", ".join(missing) + "." + hint


def _build_provider_prompt(destination: str, dates: str, budget: str) -> str:
    return (
        "Find flight options for the following travel request:\n"
        f"- Destination: {destination}\n"
        f"- Dates: {dates}\n"
        f"- Budget: {budget}\n\n"
        "Return a concise list of the best flight options (times, airlines, and approximate price) and any important assumptions."
    )


def _ask_agent_with_model(data: ChatMessage, agent_slug: str, message: str, model: str, timeout_s: int = 120) -> str:
    parsed = urlparse(data.url)
    base_url = f"{parsed.scheme}://{parsed.netloc}"
    ask_url = f"{base_url}/api/internal/v1/agents/{agent_slug}/ask"

    payload: Dict[str, Any] = {
        "message": message,
        "thread_id": data.thread_id,
        "conversation_id": data.conversation_id,
        # Fix: ensure backend can persist `model` (non-null DB constraint).
        "model": model,
    }

    headers = getattr(data, "headers", {}) or {}
    resp = requests.post(
        ask_url,
        json=payload,
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            **headers,
        },
        timeout=timeout_s,
    )
    resp.raise_for_status()

    body = resp.json()
    content = (
        body.get("content")
        or body.get("result", {}).get("content")
        or body.get("result", {}).get("message", {}).get("content")
        or body.get("data", {}).get("content")
        or ""
    )
    return content if content else str(body)


async def process_message(data: ChatMessage):
    handler = PatchedOrcaHandler()
    session = handler.begin(data)

    try:
        # Orca provides per-request variables (API keys, config, etc.) via `data.variables`.
        variables = Variables(data.variables)
        _ = variables  # currently unused; keep for future LLM/provider integrations.

        destination, dates, budget = _extract_request_fields(data)

        missing: List[str] = []
        if not destination:
            missing.append("where you want to go (destination)")
        if not dates:
            missing.append("when you want to travel (dates)")
        if not budget:
            missing.append("your budget (rough is fine)")

        if missing:
            session.stream(
                _format_missing_question(missing)
                + "\n\nI parsed what you wrote as:\n"
                + f"- destination: {destination or 'not found'}\n"
                + f"- dates: {dates or 'not found'}\n"
                + f"- budget: {budget or 'not found'}"
            )
            session.close()
            return

        provider_fragment = "SkyMock Air Flight Provider TEAM 4"
        provider_slug = _find_provider_slug(session, provider_fragment)
        if not provider_slug:
            session.stream(
                f"I couldn't find the provider '{provider_fragment}' among connected agents. Check Orca connections and try again."
            )
            session.close()
            return

        model = getattr(data, "model", None) or DEFAULT_ORCA_MODEL

        provider_message = _build_provider_prompt(destination=destination, dates=dates, budget=budget)
        provider_response = _ask_agent_with_model(
            data=data,
            agent_slug=provider_slug,
            message=provider_message,
            model=model,
        )

        session.stream(
            "Here are the best flight options I found for your trip:\n\n"
            f"Destination: {destination}\n"
            f"Dates: {dates}\n"
            f"Budget: {budget}\n\n"
            f"{provider_response}"
        )
        session.close()

    except Exception as e:
        logger.exception("Error processing message")
        try:
            session.error("Something went wrong.", exception=e)
        except Exception:
            # If error streaming fails (e.g., backend insert fails), avoid masking original issue.
            logger.exception("Failed to send error response")


app, orca = create_agent_app(
    process_message_func=process_message,
    title="Consumer Agent",
    description="Personal travel assistant with agent delegation",
)

if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=8001)
