"""Unit tests for the official Antigravity CLI (`agy`) LLM provider."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import sys
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

# Ensure real app.config is imported
if "app.config" in sys.modules and isinstance(sys.modules["app.config"], MagicMock):
    del sys.modules["app.config"]

for mod in ["fastapi", "google", "google.genai", "httpx"]:
    try:
        __import__(mod)
    except (ImportError, AttributeError):
        if mod not in sys.modules:
            sys.modules[mod] = MagicMock()

from app.config import Settings
from app.models import CsvRefineResponse, MultiReceiptModel, ReceiptModel
from app.receipt_processing import (
    _extract_with_agy,
    _parse_agy_cli_output,
    _run_llm_extraction,
)


def test_agy_settings() -> None:
    print("Testing Antigravity CLI Settings...")
    for alias in ("agy", "antigravity", "agy-cli", "AGY"):
        s = Settings(
            firefly_iii_url="http://firefly.local",
            firefly_iii_token="tok",
            LLM_PROVIDER=alias,
            AGY_BIN="/usr/local/bin/agy",
            AGY_MODEL="gemini-helium",
            AGY_EFFORT="low",
            AGY_SANDBOX=True,
        )
        assert s.effective_llm_provider == "agy", f"Expected agy for {alias}, got {s.effective_llm_provider}"
        assert s.agy_bin == "/usr/local/bin/agy"
        assert s.agy_model == "gemini-helium"
        assert s.agy_effort == "low"
        assert s.agy_sandbox is True
    print("Antigravity CLI Settings tests passed!")


def test_parse_agy_cli_output() -> None:
    print("Testing _parse_agy_cli_output...")

    # 1. Preferred structured_output field (ReceiptModel)
    envelope_structured = json.dumps(
        {
            "conversation_id": "11111111-2222-3333-4444-555555555555",
            "status": "SUCCESS",
            "response": "Done",
            "structured_output": {
                "date": "2026-12-28",
                "amount": 18.45,
                "store_name": "Lidl Österreich",
                "description": "Groceries",
                "category": "Groceries",
                "budget": "Monthly",
            },
        }
    )
    receipt = _parse_agy_cli_output(envelope_structured, ReceiptModel)
    assert isinstance(receipt, ReceiptModel)
    assert receipt.store_name == "Lidl Österreich"
    assert receipt.amount == 18.45

    # 2. Fallback to `response` string containing JSON (MultiReceiptModel)
    envelope_response = json.dumps(
        {
            "status": "SUCCESS",
            "response": json.dumps(
                {
                    "transactions": [
                        {
                            "date": "2026-12-28",
                            "amount": 12.0,
                            "store_name": "Billa",
                            "description": "Snacks",
                            "category": "Groceries",
                            "budget": None,
                        }
                    ]
                }
            ),
        }
    )
    multi = _parse_agy_cli_output(envelope_response, MultiReceiptModel)
    assert isinstance(multi, MultiReceiptModel)
    assert len(multi.transactions) == 1
    assert multi.transactions[0].store_name == "Billa"

    # 2b. Single receipt dict when MultiReceiptModel is requested wraps cleanly
    envelope_single_for_multi = json.dumps(
        {
            "status": "SUCCESS",
            "structured_output": {
                "date": "2026-12-28",
                "amount": 20.50,
                "store_name": "Lidl Österreich",
                "description": "Groceries",
                "category": "Groceries",
                "budget": "Monthly",
            },
        }
    )
    multi_wrapped = _parse_agy_cli_output(envelope_single_for_multi, MultiReceiptModel)
    assert len(multi_wrapped.transactions) == 1
    assert multi_wrapped.transactions[0].store_name == "Lidl Österreich"
    assert multi_wrapped.transactions[0].amount == 20.50

    # 3. CsvRefineResponse
    envelope_csv = json.dumps(
        {
            "status": "SUCCESS",
            "structured_output": {
                "updates": [
                    {
                        "index": 0,
                        "store_name": "Lidl",
                        "description": "Weekly groceries",
                        "category": "Groceries",
                        "budget": "Monthly",
                        "transaction_type": "withdrawal",
                    }
                ]
            },
        }
    )
    csv_res = _parse_agy_cli_output(envelope_csv, CsvRefineResponse)
    assert isinstance(csv_res, CsvRefineResponse)
    assert len(csv_res.updates) == 1
    assert csv_res.updates[0].store_name == "Lidl"

    # 4. Error envelope raises RuntimeError
    error_env = json.dumps({"status": "ERROR", "error": "Quota exceeded"})
    try:
        _parse_agy_cli_output(error_env, ReceiptModel)
        raise AssertionError("Expected RuntimeError on ERROR status")
    except RuntimeError as exc:
        assert "Quota exceeded" in str(exc)

    print("_parse_agy_cli_output tests passed!")


def test_extract_with_agy_subprocess() -> None:
    print("Testing _extract_with_agy subprocess invocation & flags...")

    async def _run() -> None:
        settings = Settings(
            firefly_iii_url="http://firefly.local",
            firefly_iii_token="tok",
            LLM_PROVIDER="agy",
            AGY_BIN="agy",
            AGY_MODEL="gemini-helium",
            AGY_EFFORT="low",
            LLM_TIMEOUT=120.0,
        )

        captured: dict = {}

        fake_stdout = json.dumps(
            {
                "status": "SUCCESS",
                "structured_output": {
                    "date": "2026-12-28",
                    "amount": 29.99,
                    "store_name": "Lidl AT",
                    "description": "Weekly shop",
                    "category": "Groceries",
                    "budget": "Monthly",
                },
            }
        ).encode("utf-8")

        async def fake_create_subprocess_exec(*cmd, **kwargs):
            captured["cmd"] = list(cmd)
            captured["cwd"] = kwargs.get("cwd")

            # Verify schema file exists and has no "default" keys
            schema_idx = cmd.index("--json-schema") + 1
            schema_path = cmd[schema_idx]
            assert os.path.isfile(schema_path)
            schema_obj = json.loads(open(schema_path, encoding="utf-8").read())
            assert '"default":' not in json.dumps(schema_obj)

            # Verify receipt.jpg exists when image_base64 was supplied
            if "--add-dir" in cmd:
                img_path = os.path.join(kwargs["cwd"], "receipt.jpg")
                assert os.path.isfile(img_path)
                captured["img_bytes"] = open(img_path, "rb").read()

            proc = MagicMock()
            proc.returncode = 0

            async def _communicate(input=None):
                captured["stdin"] = input.decode("utf-8") if input else ""
                return fake_stdout, b""

            proc.communicate = _communicate
            return proc

        fake_img_b64 = base64.b64encode(b"\xff\xd8\xffFAKEJPEG").decode("ascii")

        with patch("shutil.which", return_value="/home/user/.local/bin/agy"):
            with patch("asyncio.create_subprocess_exec", side_effect=fake_create_subprocess_exec):
                res = await _extract_with_agy(
                    "Extract receipt details from image.",
                    image_base64=fake_img_b64,
                    settings=settings,
                    response_model=ReceiptModel,
                )

        assert res.store_name == "Lidl AT"
        assert res.amount == 29.99
        cmd = captured["cmd"]
        assert cmd[0] == "/home/user/.local/bin/agy"
        assert "-p" in cmd
        assert "--output-format" in cmd and cmd[cmd.index("--output-format") + 1] == "json"
        assert "--disable-slash-commands" in cmd
        assert "--model" in cmd and cmd[cmd.index("--model") + 1] == "gemini-helium"
        assert "--effort" in cmd and cmd[cmd.index("--effort") + 1] == "low"
        assert "--print-timeout" in cmd and cmd[cmd.index("--print-timeout") + 1] == "120s"
        assert "--add-dir" in cmd
        assert captured["img_bytes"] == b"\xff\xd8\xffFAKEJPEG"
        p_arg = cmd[cmd.index("-p") + 1]
        assert "Extract receipt details" in p_arg

        # Verify temp directory was cleaned up after context exit
        assert not os.path.exists(captured["cwd"])

        # Missing binary raises clear RuntimeError
        with patch("shutil.which", return_value=None):
            try:
                await _extract_with_agy("prompt", None, settings, ReceiptModel)
                raise AssertionError("Expected RuntimeError when agy is missing")
            except RuntimeError as exc:
                assert "not found on PATH" in str(exc)

    asyncio.run(_run())
    print("_extract_with_agy tests passed!")


def test_run_llm_extraction_agy_and_fallback() -> None:
    print("Testing _run_llm_extraction routing to agy and fallback...")

    async def _run() -> None:
        agy_receipt = ReceiptModel(
            date="2026-12-28",
            amount=15.5,
            store_name="Lidl Via AGY",
            description="Bread & milk",
            category="Groceries",
            budget="Monthly",
        )
        ollama_receipt = ReceiptModel(
            date="2026-12-28",
            amount=15.5,
            store_name="Lidl Via Ollama Fallback",
            description="Bread & milk",
            category="Groceries",
            budget="Monthly",
        )

        settings_agy = Settings(
            firefly_iii_url="http://firefly.local",
            firefly_iii_token="tok",
            LLM_PROVIDER="agy",
            OLLAMA_BASE_URL="http://192.168.0.58:11434/v1",
            OLLAMA_MODEL="qwen2.5:3b",
            LLM_FALLBACK_ENABLED=True,
        )

        # 1. Primary agy succeeds
        with patch(
            "app.receipt_processing._extract_with_agy",
            new_callable=AsyncMock,
            return_value=agy_receipt,
        ) as mock_agy:
            res = await _run_llm_extraction("Test prompt", settings=settings_agy)
            assert res.store_name == "Lidl Via AGY"
            assert mock_agy.called

        # 2. Primary agy fails -> automatically falls back to Ollama
        with patch(
            "app.receipt_processing._extract_with_agy",
            new_callable=AsyncMock,
            side_effect=RuntimeError("agy quota limit reached"),
        ):
            with patch(
                "app.receipt_processing._extract_with_router",
                new_callable=AsyncMock,
                return_value=ollama_receipt,
            ) as mock_router:
                res2 = await _run_llm_extraction("Test prompt", settings=settings_agy)
                assert res2.store_name == "Lidl Via Ollama Fallback"
                assert mock_router.called

        # 3. Fallback disabled -> re-raises agy error
        settings_no_fb = Settings(
            firefly_iii_url="http://firefly.local",
            firefly_iii_token="tok",
            LLM_PROVIDER="agy",
            OLLAMA_BASE_URL="http://192.168.0.58:11434/v1",
            LLM_FALLBACK_ENABLED=False,
        )
        with patch(
            "app.receipt_processing._extract_with_agy",
            new_callable=AsyncMock,
            side_effect=RuntimeError("agy offline"),
        ):
            with patch(
                "app.receipt_processing._extract_with_router",
                new_callable=AsyncMock,
                return_value=ollama_receipt,
            ) as mock_router_disabled:
                try:
                    await _run_llm_extraction("Test prompt", settings=settings_no_fb)
                    raise AssertionError("Expected RuntimeError when fallback is disabled")
                except RuntimeError as exc:
                    assert "agy offline" in str(exc)
                assert not mock_router_disabled.called

    asyncio.run(_run())
    print("_run_llm_extraction agy routing & fallback tests passed!")


if __name__ == "__main__":
    test_agy_settings()
    test_parse_agy_cli_output()
    test_extract_with_agy_subprocess()
    test_run_llm_extraction_agy_and_fallback()
    print("\nALL AGY PROVIDER TESTS PASSED SUCCESSFULLY!")
