import logging
import json
from datetime import datetime, timedelta
from urllib.parse import urljoin

import requests

from .config import get_settings

logger = logging.getLogger(__name__)

# Increase timeout for all requests
TIMEOUT = 30


def get_firefly_categories():
    settings = get_settings()
    url = urljoin(settings.firefly_api_url, "categories")
    headers = {
        "Authorization": f"Bearer {settings.firefly_iii_token}",
        "Accept": "application/json",
    }
    try:
        response = requests.get(url, headers=headers, timeout=TIMEOUT)
        response.raise_for_status()
        categories_data = response.json().get("data", [])
        return [
            category["attributes"]["name"]
            for category in categories_data
            if "attributes" in category and "name" in category["attributes"]
        ]
    except requests.exceptions.Timeout:
        logger.warning("Request to Firefly III timed out when fetching categories")
        return []
    except Exception as e:
        logger.warning(f"Error fetching categories: {e}")
        return []


def get_firefly_budgets():
    settings = get_settings()
    url = urljoin(settings.firefly_api_url, "budgets")
    headers = {
        "Authorization": f"Bearer {settings.firefly_iii_token}",
        "Accept": "application/json",
    }
    try:
        response = requests.get(url, headers=headers, timeout=TIMEOUT)
        response.raise_for_status()
        budgets_data = response.json().get("data", [])
        return [
            budget["attributes"]["name"]
            for budget in budgets_data
            if "attributes" in budget and "name" in budget["attributes"]
        ]
    except requests.exceptions.Timeout:
        logger.warning("Request to Firefly III timed out when fetching budgets")
        return []
    except Exception as e:
        logger.warning(f"Error fetching budgets: {e}")
        return []


def get_firefly_asset_accounts():
    settings = get_settings()
    url = urljoin(settings.firefly_api_url, "accounts")
    headers = {
        "Authorization": f"Bearer {settings.firefly_iii_token}",
        "Accept": "application/json",
    }
    params = {
        "type": "asset"  # Only fetch asset accounts
    }
    try:
        response = requests.get(url, headers=headers, params=params, timeout=TIMEOUT)
        response.raise_for_status()
        accounts_data = response.json().get("data", [])
        return [
            account["attributes"]["name"]
            for account in accounts_data
            if "attributes" in account and "name" in account["attributes"]
        ]
    except requests.exceptions.Timeout:
        logger.warning("Request to Firefly III timed out when fetching asset accounts")
        return []
    except Exception as e:
        logger.warning(f"Error fetching asset accounts: {e}")
        return []


def ensure_firefly_asset_account(account_name: str) -> bool:
    """
    Ensure an asset account exists in Firefly III, creating it if necessary.
    Useful when transferring to a friend or tracking reimbursements.
    """
    if not account_name or not str(account_name).strip():
        return False
    clean_name = str(account_name).strip()
    try:
        existing = get_firefly_asset_accounts()
        if any(a.strip().lower() == clean_name.lower() for a in existing):
            return True
    except Exception as e:
        logger.warning(f"Warning: Failed to check existing asset accounts: {e}")

    settings = get_settings()
    if not settings.firefly_iii_url or not settings.firefly_iii_token:
        return False

    url = urljoin(settings.firefly_api_url, "accounts")
    headers = {
        "Authorization": f"Bearer {settings.firefly_iii_token}",
        "Accept": "application/json",
        "Content-Type": "application/json",
    }
    payload = {
        "name": clean_name,
        "type": "asset",
    }
    try:
        response = requests.post(url, headers=headers, json=payload, timeout=TIMEOUT)
        if response.status_code in (200, 201):
            logger.info(f"Created new asset account in Firefly III: {clean_name}")
            return True
        elif response.status_code == 422:
            # Might already exist or validation warning
            logger.info(f"Asset account '{clean_name}' creation returned 422 (may already exist).")
            return True
        else:
            logger.warning(f"Failed to create asset account '{clean_name}': {response.status_code} {response.text}")
            return False
    except Exception as e:
        logger.warning(f"Error ensuring asset account '{clean_name}': {e}")
        return False


def check_duplicate_transactions(
    date_str: str,
    amount: float,
    store_name: str = "",
    tolerance_days: int = 1,
) -> list[dict]:
    """
    Check Firefly III for existing transactions that match the given receipt's date and amount.
    Returns a list of potential duplicate transactions.
    """
    settings = get_settings()
    if not settings.firefly_iii_url or not settings.firefly_iii_token:
        return []

    try:
        target_amount = float(amount)
        if target_amount <= 0:
            return []
    except (ValueError, TypeError):
        return []

    try:
        target_date = datetime.strptime(date_str.strip(), "%Y-%m-%d").date()
    except (ValueError, AttributeError):
        return []

    start_date = target_date - timedelta(days=max(0, tolerance_days))
    end_date = target_date + timedelta(days=max(0, tolerance_days))

    url = urljoin(settings.firefly_api_url, "transactions")
    headers = {
        "Authorization": f"Bearer {settings.firefly_iii_token}",
        "Accept": "application/json",
    }
    params = {
        "start": start_date.strftime("%Y-%m-%d"),
        "end": end_date.strftime("%Y-%m-%d"),
        "limit": 100,
    }

    try:
        response = requests.get(url, headers=headers, params=params, timeout=TIMEOUT)
        response.raise_for_status()
        data = response.json().get("data", [])
    except Exception as e:
        logger.warning(f"Warning: Could not check for duplicate transactions in Firefly III: {e}")
        return []

    duplicates = []
    store_clean = (store_name or "").strip().lower()

    for item in data:
        attributes = item.get("attributes", {})
        sub_txs = attributes.get("transactions", [])
        for sub in sub_txs:
            # Skip income deposits
            if sub.get("type") == "deposit":
                continue

            try:
                sub_amount = float(sub.get("amount", 0.0))
            except (ValueError, TypeError):
                continue

            # Check if amounts match within 0.01
            if abs(abs(sub_amount) - abs(target_amount)) > 0.01:
                continue

            sub_date_str = (sub.get("date") or "")[:10]
            sub_dest = (sub.get("destination_name") or "").strip().lower()
            sub_desc = (sub.get("description") or "").strip().lower()

            date_matches = (sub_date_str == date_str)
            store_matches = bool(
                store_clean
                and (
                    store_clean == sub_dest
                    or store_clean in sub_dest
                    or sub_dest in store_clean
                    or store_clean in sub_desc
                )
            )

            # Determine confidence & reason
            if date_matches and store_matches:
                confidence = "high"
                reason = "Exact match: same date, amount, and store"
            elif date_matches:
                confidence = "medium"
                reason = "Same date and amount"
            elif store_matches:
                confidence = "medium"
                try:
                    diff = (
                        datetime.strptime(sub_date_str, "%Y-%m-%d").date()
                        - target_date
                    ).days
                    day_word = (
                        "yesterday"
                        if diff == -1
                        else ("tomorrow" if diff == 1 else f"{abs(diff)} days away")
                    )
                except Exception:
                    day_word = "nearby date"
                reason = f"Same amount and store ({day_word})"
            else:
                # Different date and different store: skip to avoid false positives
                continue

            duplicates.append(
                {
                    "id": sub.get("transaction_journal_id") or item.get("id"),
                    "date": sub_date_str,
                    "amount": sub_amount,
                    "currency_symbol": sub.get("currency_symbol") or "$",
                    "currency_code": sub.get("currency_code") or "",
                    "description": sub.get("description") or "",
                    "destination_name": sub.get("destination_name") or "Unknown",
                    "source_name": sub.get("source_name") or "",
                    "category_name": sub.get("category_name") or "",
                    "budget_name": sub.get("budget_name") or "",
                    "confidence": confidence,
                    "reason": reason,
                }
            )

    return duplicates


def create_firefly_transaction(
    receipt,
    source_account="Cash wallet",
    tags: list[str] | None = None,
    transaction_type: str | None = None,
    destination_account: str | None = None,
):
    tx_type = (
        transaction_type
        or getattr(receipt, "transaction_type", None)
        or "withdrawal"
    ).strip().lower()

    dest_acc = (
        destination_account
        or getattr(receipt, "destination_account", None)
        or ""
    ).strip()

    if tx_type == "transfer":
        effective_dest = dest_acc or getattr(receipt, "store_name", "")
        if effective_dest.strip().lower() == source_account.strip().lower():
            raise ValueError(
                f"Source and destination accounts cannot be the same for a transfer ({source_account})."
            )

    settings = get_settings()
    url = urljoin(settings.firefly_api_url, "transactions")
    headers = {
        "Authorization": f"Bearer {settings.firefly_iii_token}",
        "Accept": "application/json",
        "Content-Type": "application/json",
    }

    # Format the date and time to ISO 8601 format
    receipt_date = receipt.date.strip() if getattr(receipt, "date", None) else ""
    receipt_time = getattr(receipt, "time", None)

    # If receipt.date contains time (e.g. "2026-10-28 14:35" or "2026-10-28T14:35"), separate them
    if "T" in receipt_date:
        parts = receipt_date.split("T", 1)
        receipt_date = parts[0].strip()
        if not receipt_time and len(parts) > 1:
            receipt_time = parts[1].strip()
    elif " " in receipt_date:
        parts = receipt_date.split(" ", 1)
        receipt_date = parts[0].strip()
        if not receipt_time and len(parts) > 1:
            receipt_time = parts[1].strip()

    time_str = "00:00:00"
    if receipt_time and str(receipt_time).strip():
        t_cleaned = str(receipt_time).strip().replace("h", ":").replace("H", ":")
        time_formats = [
            "%H:%M",
            "%H:%M:%S",
            "%I:%M %p",
            "%I:%M:%S %p",
            "%I:%M%p",
            "%I:%M:%S%p",
        ]
        for tf in time_formats:
            try:
                parsed_t = datetime.strptime(t_cleaned, tf)
                time_str = parsed_t.strftime("%H:%M:%S")
                break
            except ValueError:
                continue

    try:
        date_obj = datetime.strptime(receipt_date, "%Y-%m-%d")
        h, m, s = [int(x) for x in time_str.split(":")[:3]]
        date_obj = date_obj.replace(hour=h, minute=m, second=s)
        formatted_date = date_obj.strftime("%Y-%m-%dT%H:%M:%S")
    except ValueError:
        logger.warning(f"Invalid date format: {receipt.date}. Using current datetime instead.")
        formatted_date = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")

    raw_budget = getattr(receipt, "budget", None)
    budget_name = None
    if raw_budget:
        clean_b = str(raw_budget).strip()
        if clean_b and clean_b.lower() not in ("none", "null", ""):
            # Firefly rejects unknown budget names (unlike categories, which it creates),
            # so only send a budget that exists, using its canonical name.
            existing = {b.lower(): b for b in (get_firefly_budgets() or [])}
            budget_name = existing.get(clean_b.lower())
            if budget_name is None:
                logger.warning(f"Budget '{clean_b}' does not exist in Firefly III; creating transaction without budget")

    raw_cat = getattr(receipt, "category", None)
    category_name = None
    if raw_cat:
        clean_c = str(raw_cat).strip()
        if clean_c and clean_c.lower() not in ("none", "null", ""):
            category_name = clean_c

    tx_type = (
        transaction_type
        or getattr(receipt, "transaction_type", None)
        or "withdrawal"
    ).strip().lower()

    dest_acc = (
        destination_account
        or getattr(receipt, "destination_account", None)
        or ""
    ).strip()

    if tx_type == "transfer":
        effective_dest = dest_acc or receipt.store_name
        if effective_dest.strip().lower() == source_account.strip().lower():
            raise ValueError(
                f"Source and destination accounts cannot be the same for a transfer ({source_account})."
            )
        try:
            ensure_firefly_asset_account(effective_dest)
        except Exception as e:
            logger.warning(f"Warning: Could not auto-ensure asset account '{effective_dest}': {e}")
        tx_data = {
            "type": "transfer",
            "date": formatted_date,
            "amount": str(receipt.amount),
            "description": receipt.description or f"Transfer to {effective_dest}",
            "source_name": source_account,
            "destination_name": effective_dest,
            "category_name": category_name,
            "budget_name": None,  # Firefly III does not allow budgets on transfers
            "tags": tags if tags is not None else ["automated", "transfer"],
        }
    elif tx_type == "deposit":
        tx_data = {
            "type": "deposit",
            "date": formatted_date,
            "amount": str(receipt.amount),
            "description": receipt.description,
            "source_name": receipt.store_name,
            "destination_name": source_account,
            "category_name": category_name,
            "budget_name": None,
            "tags": tags if tags is not None else ["automated", "deposit"],
        }
    else:  # withdrawal
        tx_data = {
            "type": "withdrawal",
            "date": formatted_date,
            "amount": str(receipt.amount),
            "description": receipt.description,
            "destination_name": receipt.store_name,
            "source_name": source_account,
            "category_name": category_name,
            "budget_name": budget_name,
            "tags": tags if tags is not None else ["automated"],
        }

    payload = {"transactions": [tx_data]}

    try:
        logger.debug(f"Sending transaction to Firefly III: {json.dumps(payload, indent=2)}")
        response = requests.post(url, headers=headers, json=payload, timeout=TIMEOUT)

        # Log response details for debugging
        logger.info(f"Response status: {response.status_code}")
        logger.debug(f"Response headers: {response.headers}")

        if response.status_code in [200, 201]:  # Accept both 200 and 201 as success
            return response.json()
        elif response.status_code == 401:
            raise Exception(
                "Authentication failed. Please check your Firefly III API token."
            )
        elif response.status_code == 403:
            raise Exception(
                "You don't have permission to create transactions. Please check your Firefly III permissions."
            )
        elif response.status_code == 404:
            raise Exception(
                "The Firefly III API endpoint was not found. Please check your Firefly III URL."
            )
        elif response.status_code == 422:
            error_data = response.json()
            error_message = "Validation error: "
            if "message" in error_data:
                error_message += error_data["message"]
            else:
                error_message += "Invalid data provided to Firefly III."
            raise Exception(error_message)
        elif response.status_code >= 500:
            raise Exception(
                f"Firefly III server error (HTTP {response.status_code}). The server might be experiencing issues."
            )
        else:
            error_message = f"Error creating transaction: HTTP {response.status_code}"
            try:
                error_data = response.json()
                if "message" in error_data:
                    error_message += f" - {error_data['message']}"
            except Exception:
                error_message += f" - {response.text}"
            raise Exception(error_message)
    except requests.exceptions.Timeout:
        logger.warning("Request to Firefly III timed out when creating transaction")
        raise Exception(
            "The request to Firefly III timed out. The server might be experiencing high load or connectivity issues."
        )
    except requests.exceptions.ConnectionError:
        logger.warning("Connection error when creating transaction")
        raise Exception(
            "Could not connect to Firefly III. Please check your internet connection and Firefly III URL."
        )
    except requests.exceptions.RequestException as e:
        logger.warning(f"Error creating transaction: {e}")
        raise Exception(f"Error communicating with Firefly III: {str(e)}")


def attach_image_to_transaction(
    transaction_journal_id: int, image_bytes: bytes, filename: str
):
    """Attach an image to a Firefly III transaction journal."""
    settings = get_settings()
    headers = {
        "Authorization": f"Bearer {settings.firefly_iii_token}",
        "Accept": "application/json",
        "Content-Type": "application/json",
    }

    # Step 1: Create the attachment metadata
    url = urljoin(settings.firefly_api_url, "attachments")
    payload = {
        "filename": filename,
        "attachable_type": "TransactionJournal",
        "attachable_id": transaction_journal_id,
    }

    response = requests.post(url, headers=headers, json=payload, timeout=TIMEOUT)
    response.raise_for_status()
    attachment_id = response.json()["data"]["id"]

    # Step 2: Upload the image bytes
    upload_url = urljoin(settings.firefly_api_url, f"attachments/{attachment_id}/upload")
    upload_headers = {
        "Authorization": f"Bearer {settings.firefly_iii_token}",
        "Content-Type": "application/octet-stream",
    }

    response = requests.post(
        upload_url, headers=upload_headers, data=image_bytes, timeout=TIMEOUT
    )
    response.raise_for_status()
    logger.info(f"Attachment {attachment_id} uploaded for journal {transaction_journal_id}")
