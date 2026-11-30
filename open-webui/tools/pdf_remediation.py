"""
title: PDF Accessibility Remediation
author: UC Davis Library
version: 0.2.0
required_open_webui_version: 0.11.0
description: Make PDFs uploaded to the chat accessible (PDF/UA-1 tagging, OCR text layer, alt text, veraPDF check) using argonath's remediation service. Files are kept in the user's argonath workspace (/workspace/<user>/remediation-*) for a limited time.
"""

import asyncio
import io
import json
import logging
import time
import uuid
from datetime import datetime
from typing import Any, Awaitable, Callable, Optional

import aiohttp
from pydantic import BaseModel, Field

from open_webui.models.chats import Chats
from open_webui.models.files import FileForm, Files
from open_webui.storage.provider import Storage

log = logging.getLogger(__name__)

EventEmitter = Optional[Callable[[dict], Awaitable[None]]]


class Tools:
    """Open WebUI tool that sends chat PDFs to argonath's remediation service
    (argonath repo, services/remediation), which runs one
    workspace_pdf_remediation Dagster job per PDF, and brings the remediated
    PDFs back into the chat.
    """

    class Valves(BaseModel):
        """Admin settings."""

        ARGONATH_URL: str = Field(
            default="http://samwise-bridge.argonath-prod.svc.cluster.local:3000",
            description="argonath remediation service base URL.",
        )
        API_KEY: str = Field(
            default="",
            description="This client's key in the remediation service's API_KEYS (the samwise=<key> entry).",
        )
        WAIT_SECONDS: int = Field(
            default=600,
            description="How long remediate_pdf waits for the job before handing back a run id. Keep under the 900s ingress timeout.",
        )
        POLL_SECONDS: int = Field(default=10, description="Seconds between status checks.")
        DEFAULT_DOC_LANG: str = Field(default="en-US", description="Default document language (BCP-47).")
        MAX_FILES: int = Field(default=5, description="Most PDFs sent in one request.")

    def __init__(self):
        """Creates the tool with default valves."""
        self.valves = self.Valves()

    # ------------------------------------------------------------------
    # Tools (methods the model can call)
    # ------------------------------------------------------------------

    async def remediate_pdf(
        self,
        file_name: str = "",
        doc_lang: str = "",
        __user__: dict = None,
        __files__: list = None,
        __chat_id__: str = None,
        __message_id__: str = None,
        __oauth_token__: dict = None,
        __event_emitter__: EventEmitter = None,
    ) -> str:
        """
        Make a PDF the user uploaded to this chat accessible: adds an OCR text
        layer where needed, PDF/UA-1 structure tags, alt text for images, then
        checks the result with veraPDF. Use this when the user asks to remediate,
        tag, or make a PDF accessible / ADA / WCAG / 508 compliant. It can take
        several minutes; progress is shown to the user while it runs.
        :param file_name: Name (or part of the name) of the uploaded PDF to remediate. Leave empty to use the PDF(s) attached to the current message, or else the most recent PDF in the chat.
        :param doc_lang: Main language of the document as a BCP-47 code, e.g. "en-US" or "es". Leave empty for the default.
        :return: The outcome: download links, the accessibility check summary, and how long the files are kept.
        """
        user = __user__ or {}
        try:
            pdfs = await self._find_pdfs(file_name, user, __files__ or [], __chat_id__)
        except ValueError as e:
            return str(e)

        await self._status(__event_emitter__, f"Uploading {self._names(pdfs)} for remediation")
        # quote_fields=False keeps filenames like "Annual Report.pdf" from being percent-encoded
        form = aiohttp.FormData(quote_fields=False)
        for pdf in pdfs:
            form.add_field("file", pdf["bytes"], filename=pdf["name"], content_type="application/pdf")
        form.add_field("context", __chat_id__ or "")
        form.add_field("metadata", json.dumps({"source": "open-webui", "messageId": __message_id__}))
        form.add_field("sourceIds", json.dumps([p["id"] for p in pdfs]))
        form.add_field("docLang", doc_lang or self.valves.DEFAULT_DOC_LANG)

        try:
            started = await self._service("POST", "/api/remediations", user, __oauth_token__, data=form)
        except RuntimeError as e:
            await self._status(__event_emitter__, "Remediation could not be started", done=True)
            return f"The PDF remediation could not be started: {e}"

        request_id = started["id"]
        await self._status(__event_emitter__, self._progress(started))
        return await self._wait_and_deliver(request_id, user, __oauth_token__, __event_emitter__, __chat_id__)

    async def check_pdf_remediation(
        self,
        request_id: str,
        __user__: dict = None,
        __chat_id__: str = None,
        __oauth_token__: dict = None,
        __event_emitter__: EventEmitter = None,
    ) -> str:
        """
        Check on a PDF remediation that was still running, and deliver the
        remediated PDFs once it has finished. Use this when the user asks about
        a remediation started earlier.
        :param request_id: The request id returned when the remediation was started (remediation-...).
        :return: The current status, or the download links and accessibility summary once finished.
        """
        return await self._wait_and_deliver(
            request_id, __user__ or {}, __oauth_token__, __event_emitter__, __chat_id__, wait=False
        )

    async def set_pdf_remediation_retention(
        self,
        request_id: str,
        days: int,
        __user__: dict = None,
        __oauth_token__: dict = None,
    ) -> str:
        """
        Change how long the files from a PDF remediation are kept in the
        library's storage. Use 0 to delete them right away. The copy already
        attached to this chat is not affected.
        :param request_id: The request id of the remediation (remediation-...).
        :param days: Days from now to keep the files (capped at the maximum the service allows), or 0 to delete them now.
        :return: The new expiry date, or confirmation that the files were deleted.
        """
        try:
            result = await self._service(
                "PATCH", f"/api/remediations/{request_id}", __user__ or {}, __oauth_token__, json_body={"days": int(days)}
            )
        except RuntimeError as e:
            return f"Could not change the retention: {e}"
        if result.get("deleted"):
            return "The remediation files were deleted from library storage. The copy attached to this chat is unaffected."
        return f"The remediation files will now be kept until {self._date(result.get('expiresAt'))} ({result.get('days')} days)."

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    async def _wait_and_deliver(
        self,
        request_id: str,
        user: dict,
        oauth_token: Optional[dict],
        emitter: EventEmitter,
        chat_id: Optional[str],
        wait: bool = True,
    ) -> str:
        """Polls a request until it finishes (or the wait runs out), then attaches
        the remediated PDFs to the chat.

        :param request_id: Remediation request id.
        :param user: Open WebUI __user__.
        :param oauth_token: Open WebUI __oauth_token__.
        :param emitter: Open WebUI __event_emitter__.
        :param chat_id: Open WebUI chat id.
        :param wait: Keep polling up to WAIT_SECONDS; otherwise check once.
        :return: Markdown for the model to relay.
        """
        deadline = time.monotonic() + (self.valves.WAIT_SECONDS if wait else 0)
        last = None
        while True:
            try:
                status = await self._service("GET", f"/api/remediations/{request_id}", user, oauth_token)
            except RuntimeError as e:
                await self._status(emitter, "Could not check the remediation", done=True)
                return f"Could not check remediation {request_id}: {e}"
            if status["done"]:
                break
            progress = self._progress(status)
            if progress != last:
                last = progress
                await self._status(emitter, progress)
            if time.monotonic() >= deadline:
                await self._status(emitter, "Remediation still running", done=True)
                return (
                    f"The remediation is still running (request id `{request_id}`, status {status['status']}). "
                    f"Ask again in a few minutes and I'll check on it with check_pdf_remediation."
                )
            await asyncio.sleep(self.valves.POLL_SECONDS)

        await self._status(emitter, "Saving remediated PDFs to the chat")
        attached = []
        for item in status["items"]:
            if not item.get("download"):
                continue
            try:
                attached.append(await self._save_to_chat(status, item, user, oauth_token))
            except Exception as e:  # keep going; the cask link still works
                log.exception("saving remediated pdf failed")
                item["errors"] = item.get("errors", []) + [f"could not attach to chat: {e}"]

        if attached and emitter:
            await emitter({"type": "files", "data": {"files": [a["event"] for a in attached]}})
        await self._status(emitter, "Remediation finished", done=True)
        return self._summary(status, attached)

    async def _find_pdfs(self, file_name: str, user: dict, files: list, chat_id: Optional[str]) -> list:
        """Picks the PDFs to remediate and reads them.

        :param file_name: Optional (partial) name to match.
        :param user: Open WebUI __user__.
        :param files: Open WebUI __files__ for this message.
        :param chat_id: Open WebUI chat id, to look further back in the chat.
        :return: [{"id", "name", "bytes"}].
        :raises ValueError: With a message for the user when nothing suitable is found.
        """
        def is_pdf(ref):
            return ref["name"].lower().endswith(".pdf") or ref.get("content_type") == "application/pdf"

        current = [r for r in (self._file_ref(f) for f in files) if r and is_pdf(r)]
        if current and not file_name:
            # PDFs attached to this message: remediate all of them
            pdfs = current
        else:
            history = await self._chat_file_refs(chat_id, user)
            pdfs = [r for r in self._dedupe(history + current) if is_pdf(r)]
            if file_name:
                needle = file_name.lower()
                pdfs = [p for p in pdfs if needle in p["name"].lower()]
            else:
                pdfs = pdfs[-1:]  # just the most recent PDF in the chat
        if not pdfs:
            hint = f" matching '{file_name}'" if file_name else ""
            raise ValueError(f"I couldn't find an uploaded PDF{hint} in this chat. Please attach the PDF and ask again.")
        pdfs = pdfs[: self.valves.MAX_FILES]

        found = []
        for ref in pdfs:
            record = await Files.get_file_by_id(ref["id"])
            if not record or (record.user_id != user.get("id") and user.get("role") != "admin"):
                continue
            local_path = await asyncio.to_thread(Storage.get_file, record.path)
            with open(local_path, "rb") as fh:
                data = fh.read()
            found.append({"id": record.id, "name": record.filename or ref["name"], "bytes": data})
        if not found:
            raise ValueError("I couldn't read the uploaded PDF. Please upload it again and retry.")
        return found

    async def _chat_file_refs(self, chat_id: Optional[str], user: dict) -> list:
        """File references from every message in the chat, oldest first.

        :param chat_id: Open WebUI chat id.
        :param user: Open WebUI __user__.
        :return: _file_ref() dicts.
        """
        if not chat_id or chat_id.startswith("local:"):
            return []
        chat = await Chats.get_chat_by_id_and_user_id(chat_id, user.get("id"))
        if not chat:
            return []
        messages = list(((chat.chat or {}).get("history") or {}).get("messages", {}).values())
        messages.sort(key=lambda m: m.get("timestamp") or 0)
        refs = []
        for message in messages:
            if message.get("role") != "user":
                continue
            refs.extend(r for r in (self._file_ref(f) for f in message.get("files") or []) if r)
        return refs

    @staticmethod
    def _file_ref(item: Any) -> Optional[dict]:
        """Normalizes one Open WebUI file entry.

        :param item: A __files__ / message files entry.
        :return: {"id", "name", "content_type"} or None for non-file entries.
        """
        if not isinstance(item, dict) or item.get("type", "file") != "file":
            return None
        inner = item.get("file") or {}
        file_id = item.get("id") or inner.get("id")
        if not file_id:
            return None
        meta = inner.get("meta") or item.get("meta") or {}
        name = item.get("name") or inner.get("filename") or meta.get("name") or ""
        return {"id": file_id, "name": name, "content_type": meta.get("content_type") or item.get("content_type")}

    @staticmethod
    def _dedupe(refs: list) -> list:
        """Drops repeated file ids, keeping the last occurrence's position.

        :param refs: _file_ref() dicts.
        :return: The same, without duplicates.
        """
        seen = {}
        for ref in refs:
            seen.pop(ref["id"], None)
            seen[ref["id"]] = ref
        return list(seen.values())

    async def _save_to_chat(self, status: dict, item: dict, user: dict, oauth_token: Optional[dict]) -> dict:
        """Downloads one remediated PDF from the service and stores it as an
        Open WebUI file owned by the user.

        :param status: The service's request status.
        :param item: One entry of status["items"].
        :param user: Open WebUI __user__.
        :param oauth_token: Open WebUI __oauth_token__.
        :return: {"id", "name", "url", "event"} where event is the chat files entry.
        """
        data = await self._service("GET", item["download"], user, oauth_token, raw=True)
        file_id = str(uuid.uuid4())
        name = item["downloadName"]
        tags = {
            "OpenWebUI-User-Email": user.get("email", ""),
            "OpenWebUI-User-Id": user.get("id", ""),
            "OpenWebUI-User-Name": user.get("name", ""),
            "OpenWebUI-File-Id": file_id,
        }
        _, path = await asyncio.to_thread(Storage.upload_file, io.BytesIO(data), f"{file_id}_{name}", tags)
        await Files.insert_new_file(
            user.get("id"),
            FileForm(
                id=file_id,
                filename=name,
                path=path,
                data={},
                meta={
                    "name": name,
                    "content_type": "application/pdf",
                    "size": len(data),
                    "data": {"argonath_remediation": status["id"], "argonath_run": status.get("runId")},
                },
            ),
        )
        url = f"/api/v1/files/{file_id}"
        return {
            "id": file_id,
            "name": name,
            "url": f"{url}/content",
            "event": {"type": "file", "id": file_id, "url": url, "name": name, "size": len(data), "content_type": "application/pdf"},
        }

    async def _service(
        self,
        method: str,
        path: str,
        user: dict,
        oauth_token: Optional[dict],
        data: Any = None,
        json_body: Optional[dict] = None,
        raw: bool = False,
    ) -> Any:
        """Calls the remediation service as the user.

        :param method: HTTP method.
        :param path: Service route, e.g. /api/remediations.
        :param user: Open WebUI __user__ (email is sent along).
        :param oauth_token: Open WebUI __oauth_token__; its access token identifies the user.
        :param data: Form data body.
        :param json_body: JSON body.
        :param raw: Return the body bytes instead of parsed JSON.
        :return: Parsed JSON, or bytes when raw.
        :raises RuntimeError: With the service's error message on a non-2xx response.
        """
        headers = {"Authorization": f"Bearer {self.valves.API_KEY}"}
        access_token = (oauth_token or {}).get("access_token")
        if access_token:
            headers["X-User-Token"] = access_token
        if user.get("email"):
            headers["X-User-Email"] = user["email"]

        timeout = aiohttp.ClientTimeout(total=300)
        url = self.valves.ARGONATH_URL.rstrip("/") + path
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.request(method, url, headers=headers, data=data, json=json_body) as res:
                    if res.status >= 400:
                        try:
                            message = (await res.json()).get("error")
                        except Exception:
                            message = (await res.text())[:300]
                        raise RuntimeError(message or f"HTTP {res.status}")
                    return await res.read() if raw else await res.json()
        except aiohttp.ClientError as e:
            raise RuntimeError(f"the remediation service is unavailable ({e})") from e

    def _summary(self, status: dict, attached: list) -> str:
        """Markdown summary of a finished request.

        :param status: The service's request status.
        :param attached: _save_to_chat() results.
        :return: Markdown.
        """
        by_name = {a["name"]: a for a in attached}
        lines = []
        if status["status"] == "SUCCESS":
            lines.append("PDF remediation finished.")
        elif status["status"] == "CANCELED":
            lines.append("The PDF remediation was canceled.")
        else:
            lines.append("The PDF remediation finished with problems.")
        lines.append("")
        for item in status["items"]:
            saved = by_name.get(item["downloadName"])
            lines.append(f"**{item['name']}**")
            if saved:
                lines.append(f"- Remediated PDF: [{saved['name']}]({saved['url']})")
            elif item.get("ok") is False:
                lines.append("- No remediated PDF was produced for this file.")
            if item.get("compliant") is True:
                lines.append(f"- veraPDF PDF/UA-1 check: passed ({item.get('passedRules')} rules)")
            elif item.get("compliant") is False:
                lines.append(
                    f"- veraPDF PDF/UA-1 check: {item.get('failedRules')} rule(s) still failing; "
                    "manual review is recommended"
                )
            if item.get("mode"):
                how = "tagged in place" if item["mode"] == "inplace" else "rebuilt from page images"
                lines.append(f"- Method: {how}")
            if item.get("fontsNotEmbedded"):
                lines.append(f"- Fonts that could not be embedded: {', '.join(item['fontsNotEmbedded'])}")
            if item.get("run") and item.get("ok") is False:
                lines.append(f"- [Processing run]({item['run']})")
            for error in item.get("errors") or []:
                lines.append(f"- Error: {error}")
            lines.append("")

        if status.get("error"):
            lines.append(f"Error: {status['error']}")
            lines.append("")
        links = status.get("links") or {}
        retention = status.get("retention") or {}
        lines.append(
            f"Library storage copy (needs argonath access): [results]({links.get('results')}), "
            f"[request folder]({links.get('folder')})."
        )
        lines.append(
            f"These library storage copies are kept until **{self._date(status.get('expiresAt'))}** "
            f"({retention.get('defaultDays', 7)} days) and then deleted. The user can ask to keep them longer "
            f"(up to {retention.get('maxDays', 30)} days) or delete them now (request id `{status['id']}`). "
            "Ask the user whether that retention is OK."
        )
        return "\n".join(lines)

    @staticmethod
    def _progress(status: dict) -> str:
        """Status line for a running request.

        :param status: The service's request status.
        :return: Short description.
        """
        labels = {
            "QUEUED": "Waiting for a worker",
            "NOT_STARTED": "Waiting for a worker",
            "STARTING": "Starting remediation",
            "STARTED": "Remediating (OCR, tagging, alt text, validation)",
            "CANCELING": "Canceling",
        }
        done = sum(1 for i in status.get("items", []) if i.get("done"))
        total = len(status.get("items", []))
        suffix = f" - {done}/{total} file(s) done" if total > 1 else ""
        return labels.get(status.get("status"), status.get("status", "Working")) + suffix

    @staticmethod
    def _names(pdfs: list) -> str:
        """Human list of file names.

        :param pdfs: [{"name"}].
        :return: e.g. "a.pdf and b.pdf".
        """
        names = [p["name"] for p in pdfs]
        return names[0] if len(names) == 1 else ", ".join(names[:-1]) + f" and {names[-1]}"

    @staticmethod
    def _date(value: Optional[str]) -> str:
        """Formats an ISO timestamp as a readable date.

        :param value: ISO 8601 timestamp.
        :return: e.g. "November 24, 2026".
        """
        if not value:
            return "unknown"
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).strftime("%B %-d, %Y")
        except ValueError:
            return value

    @staticmethod
    async def _status(emitter: EventEmitter, description: str, done: bool = False) -> None:
        """Shows a status line above the assistant message.

        :param emitter: Open WebUI __event_emitter__.
        :param description: Text to show.
        :param done: Whether this is the final status.
        """
        if emitter:
            await emitter({"type": "status", "data": {"description": description, "done": done}})
