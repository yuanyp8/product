#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import argparse
import json
import logging
import os
import shutil
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.parse import urlparse

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry


DEFAULT_SHARE_URL = "https://www.kdocs.cn/l/ci3CL10jch3O"
DEFAULT_OUT_DIR = "/opt/business/prefill"
DEFAULT_LOG_FILE = "/opt/business/prefill/download.log"
DEFAULT_TIMEOUT = 30


class DownloadError(RuntimeError):
    pass


def setup_logger(log_file: str, verbose: bool = True) -> logging.Logger:
    logger = logging.getLogger("wps_downloader")
    logger.setLevel(logging.DEBUG)
    logger.handlers.clear()

    log_path = Path(log_file)
    log_path.parent.mkdir(parents=True, exist_ok=True)

    formatter = logging.Formatter(
        fmt="%(asctime)s | %(levelname)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    file_handler = logging.FileHandler(log_file, encoding="utf-8")
    file_handler.setLevel(logging.DEBUG)
    file_handler.setFormatter(formatter)
    logger.addHandler(file_handler)

    if verbose:
        console_handler = logging.StreamHandler(sys.stdout)
        console_handler.setLevel(logging.INFO)
        console_handler.setFormatter(formatter)
        logger.addHandler(console_handler)

    return logger


def create_session() -> requests.Session:
    session = requests.Session()

    retry = Retry(
        total=3,
        connect=3,
        read=3,
        status=3,
        backoff_factor=1,
        status_forcelist=[429, 500, 502, 503, 504],
        allowed_methods=["GET", "POST"],
        raise_on_status=False,
    )

    adapter = HTTPAdapter(max_retries=retry)
    session.mount("http://", adapter)
    session.mount("https://", adapter)

    session.headers.update(
        {
            "User-Agent": (
                "Mozilla/5.0 (X11; Linux x86_64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/120.0.0.0 Safari/537.36"
            ),
            "Accept": "application/json, text/plain, */*",
            "Referer": "https://www.kdocs.cn/",
        }
    )

    cookie = os.getenv("KDOCS_COOKIE", "").strip()
    if cookie:
        session.headers.update({"Cookie": cookie})

    return session


def extract_file_id(share_url: str) -> str:
    """
    支持：
    https://www.kdocs.cn/l/ci3CL10jch3O
    https://www.kdocs.cn/l/ci3CL10jch3O?xxx=yyy
    """
    parsed = urlparse(share_url)
    parts = [p for p in parsed.path.split("/") if p]

    if not parts:
        raise DownloadError(f"无法从分享链接中解析 file_id: {share_url}")

    file_id = parts[-1].strip()
    if not file_id:
        raise DownloadError(f"file_id 为空: {share_url}")

    return file_id


def save_debug_response(debug_dir: Path, name: str, resp: requests.Response) -> None:
    debug_dir.mkdir(parents=True, exist_ok=True)

    meta = {
        "url": resp.url,
        "status_code": resp.status_code,
        "headers": dict(resp.headers),
        "text_preview": resp.text[:2000] if resp.text else "",
    }

    meta_path = debug_dir / f"{name}.json"
    body_path = debug_dir / f"{name}.body"

    meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    body_path.write_bytes(resp.content)


def parse_json_response(resp: requests.Response, debug_dir: Optional[Path], name: str) -> Dict[str, Any]:
    content_type = resp.headers.get("Content-Type", "")

    try:
        return resp.json()
    except Exception as e:
        if debug_dir:
            save_debug_response(debug_dir, name, resp)

        preview = resp.text[:500] if resp.text else ""
        raise DownloadError(
            "接口返回不是合法 JSON。"
            f" status={resp.status_code}, content_type={content_type}, preview={preview!r}"
        ) from e


def get_download_info(
    session: requests.Session,
    file_id: str,
    timeout: int,
    logger: logging.Logger,
    debug_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    api_url = f"https://www.kdocs.cn/api/v3/office/file/{file_id}/download"

    logger.info(f"请求下载信息: {api_url}")

    resp = session.get(api_url, timeout=timeout)

    logger.debug(f"下载信息响应状态: {resp.status_code}")
    logger.debug(f"下载信息响应头: {dict(resp.headers)}")

    if debug_dir:
        save_debug_response(debug_dir, "download_info_response", resp)

    if resp.status_code != 200:
        preview = resp.text[:500] if resp.text else ""
        raise DownloadError(
            f"获取下载信息失败: status={resp.status_code}, body_preview={preview!r}"
        )

    data = parse_json_response(resp, debug_dir, "download_info_json_error")

    logger.debug(f"下载信息 JSON: {json.dumps(data, ensure_ascii=False)[:3000]}")

    if "download_url" not in data:
        raise DownloadError(
            "下载信息中没有 download_url 字段。"
            f" 实际返回: {json.dumps(data, ensure_ascii=False)[:1000]}"
        )

    return data


def is_probably_xlsx(path: Path) -> bool:
    """
    xlsx 本质上是 zip 文件，文件头通常是 PK。
    这个校验可以防止把 HTML 登录页、错误页保存成 xlsx。
    """
    if not path.exists() or path.stat().st_size <= 0:
        return False

    with path.open("rb") as f:
        head = f.read(4)

    return head.startswith(b"PK")


def download_file_stream(
    session: requests.Session,
    url: str,
    output_file: Path,
    timeout: int,
    logger: logging.Logger,
    debug_dir: Optional[Path] = None,
) -> int:
    output_file.parent.mkdir(parents=True, exist_ok=True)

    tmp_file = output_file.with_suffix(output_file.suffix + ".part")

    if tmp_file.exists():
        tmp_file.unlink()

    logger.info(f"开始下载文件: {url}")
    logger.info(f"临时文件: {tmp_file}")

    with session.get(url, timeout=timeout, stream=True) as resp:
        logger.debug(f"文件下载响应状态: {resp.status_code}")
        logger.debug(f"文件下载响应头: {dict(resp.headers)}")

        if resp.status_code != 200:
            if debug_dir:
                save_debug_response(debug_dir, "file_download_error_response", resp)

            preview = resp.text[:500] if resp.text else ""
            raise DownloadError(
                f"文件下载失败: status={resp.status_code}, body_preview={preview!r}"
            )

        content_type = resp.headers.get("Content-Type", "")
        logger.info(f"Content-Type: {content_type}")

        total = 0
        with tmp_file.open("wb") as f:
            for chunk in resp.iter_content(chunk_size=1024 * 256):
                if not chunk:
                    continue
                f.write(chunk)
                total += len(chunk)

    if total <= 0:
        raise DownloadError("下载结果为空文件")

    if not is_probably_xlsx(tmp_file):
        if debug_dir:
            shutil.copy2(tmp_file, debug_dir / "not_xlsx_downloaded_body.bin")

        raise DownloadError(
            f"下载完成但不像 xlsx 文件，可能是 HTML/登录页/错误页。file={tmp_file}, size={total}"
        )

    tmp_file.replace(output_file)

    logger.info(f"下载完成: {output_file}")
    logger.info(f"文件大小: {total} bytes")

    return total


def update_latest_file(output_file: Path, latest_file: Path, logger: logging.Logger) -> None:
    """
    生成一个固定文件名 latest.xlsx，方便后续解析程序永远读这个文件。
    """
    latest_file.parent.mkdir(parents=True, exist_ok=True)

    tmp_latest = latest_file.with_suffix(latest_file.suffix + ".part")
    if tmp_latest.exists():
        tmp_latest.unlink()

    shutil.copy2(output_file, tmp_latest)
    tmp_latest.replace(latest_file)

    logger.info(f"已更新 latest 文件: {latest_file}")


def write_metadata(
    meta_file: Path,
    payload: Dict[str, Any],
    logger: logging.Logger,
) -> None:
    meta_file.parent.mkdir(parents=True, exist_ok=True)

    tmp_file = meta_file.with_suffix(meta_file.suffix + ".part")
    tmp_file.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    tmp_file.replace(meta_file)

    logger.info(f"已写入元信息: {meta_file}")


def download_wps_file(
    share_url: str,
    out_dir: str,
    log_file: str,
    latest_name: str,
    timeout: int,
    debug: bool,
) -> Path:
    logger = setup_logger(log_file=log_file, verbose=True)

    out_path = Path(out_dir)
    out_path.mkdir(parents=True, exist_ok=True)

    debug_dir = None
    if debug:
        debug_dir = out_path / "debug" / datetime.now().strftime("%Y%m%d_%H%M%S")
        debug_dir.mkdir(parents=True, exist_ok=True)
        logger.info(f"debug 目录: {debug_dir}")

    logger.info("=" * 80)
    logger.info("开始执行金山文档下载任务")
    logger.info(f"分享链接: {share_url}")

    file_id = extract_file_id(share_url)
    logger.info(f"解析得到 file_id: {file_id}")

    session = create_session()

    download_info = get_download_info(
        session=session,
        file_id=file_id,
        timeout=timeout,
        logger=logger,
        debug_dir=debug_dir,
    )

    real_url = download_info.get("download_url")
    if not real_url:
        raise DownloadError("download_url 为空")

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    output_file = out_path / f"仓库存表_{timestamp}.xlsx"
    latest_file = out_path / latest_name
    meta_file = out_path / "last_download_meta.json"

    size = download_file_stream(
        session=session,
        url=real_url,
        output_file=output_file,
        timeout=timeout,
        logger=logger,
        debug_dir=debug_dir,
    )

    update_latest_file(output_file, latest_file, logger)

    metadata = {
        "ok": True,
        "share_url": share_url,
        "file_id": file_id,
        "output_file": str(output_file),
        "latest_file": str(latest_file),
        "size": size,
        "downloaded_at": datetime.now().isoformat(timespec="seconds"),
        "download_info_keys": sorted(list(download_info.keys())),
    }

    write_metadata(meta_file, metadata, logger)

    logger.info("金山文档下载任务成功")
    logger.info("=" * 80)

    return output_file


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="下载金山文档分享文件为 xlsx")

    parser.add_argument(
        "--share-url",
        default=os.getenv("KDOCS_SHARE_URL", DEFAULT_SHARE_URL),
        help="金山文档分享链接",
    )

    parser.add_argument(
        "--out-dir",
        default=os.getenv("PREFILL_OUT_DIR", DEFAULT_OUT_DIR),
        help="输出目录",
    )

    parser.add_argument(
        "--log-file",
        default=os.getenv("PREFILL_LOG_FILE", DEFAULT_LOG_FILE),
        help="日志文件路径",
    )

    parser.add_argument(
        "--latest-name",
        default=os.getenv("PREFILL_LATEST_NAME", "latest.xlsx"),
        help="固定 latest 文件名，方便后续解析程序读取",
    )

    parser.add_argument(
        "--timeout",
        type=int,
        default=int(os.getenv("PREFILL_TIMEOUT", DEFAULT_TIMEOUT)),
        help="请求超时时间，单位秒",
    )

    parser.add_argument(
        "--debug",
        action="store_true",
        help="保存接口响应和错误响应到 debug 目录",
    )

    return parser


def main() -> int:
    parser = build_arg_parser()
    args = parser.parse_args()

    try:
        output_file = download_wps_file(
            share_url=args.share_url,
            out_dir=args.out_dir,
            log_file=args.log_file,
            latest_name=args.latest_name,
            timeout=args.timeout,
            debug=args.debug,
        )

        print(f"SUCCESS: {output_file}")
        return 0

    except Exception as e:
        logger = setup_logger(log_file=args.log_file, verbose=True)
        logger.exception(f"下载失败: {e}")
        print(f"FAILED: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())