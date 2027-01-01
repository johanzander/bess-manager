#!/usr/bin/env python3
"""MCP Server for BESS debug log analysis.

This server exposes tools for Claude Code to analyze BESS debug logs:
- fetch_live_debug: Fetch live debug data from running BESS instance
- list_debug_logs: List available debug log files
- read_debug_log: Read a specific debug log
- get_log_summary: Extract key metrics and status from a log
- search_log: Search for patterns in a log file

Configuration (reads from .env file in project root):
- HA_URL: Home Assistant URL (e.g., http://homeassistant.local:8123)
- HA_TOKEN: Long-lived access token of a Home Assistant administrator

BESS is reached through Home Assistant, the same way as from the sidebar.

Fetched logs are saved to .bess-logs/ directory (gitignored).

Optional environment variable overrides:
- BESS_LOG_DIR: Local directory for cached/saved debug logs (default: .bess-logs/)
- BESS_SKIP_SSL_VERIFY: Set to "true" to skip SSL certificate verification
"""

import json
import os
import re
import ssl
import sys
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

import websocket

# Configuration
PROJECT_ROOT = Path(__file__).parent.parent
DEFAULT_LOG_DIR = PROJECT_ROOT / ".bess-logs"
ENV_FILE = PROJECT_ROOT / ".env"


def load_env_file() -> dict[str, str]:
    """Load environment variables from .env file.

    Returns:
        Dict of environment variable name to value.
    """
    env_vars = {}
    if ENV_FILE.exists():
        with open(ENV_FILE) as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    key, _, value = line.partition("=")
                    env_vars[key.strip()] = value.strip()
    return env_vars


def get_config() -> tuple[str, str]:
    """Get Home Assistant URL and access token from environment or .env file.

    Returns:
        Tuple of (ha_url, ha_token).
    """
    # Environment variables override the .env file
    config = {**load_env_file(), **os.environ}
    return config.get("HA_URL", "").rstrip("/"), config.get("HA_TOKEN", "")


# Load configuration
HA_URL, HA_TOKEN = get_config()


def get_log_dir() -> Path:
    """Get the configured log directory."""
    log_dir = os.environ.get("BESS_LOG_DIR")
    if log_dir:
        return Path(log_dir)
    return DEFAULT_LOG_DIR


def open_ingress_session(ssl_context: ssl.SSLContext) -> tuple[str, str]:
    """Open BESS the way the Home Assistant sidebar does.

    Returns:
        Tuple of (base URL of the running BESS add-on, session cookie).
    """
    ws = websocket.create_connection(
        HA_URL.replace("http", "ws", 1) + "/api/websocket",
        sslopt={"context": ssl_context},
        timeout=20,
    )
    try:
        ws.recv()  # auth_required
        ws.send(json.dumps({"type": "auth", "access_token": HA_TOKEN}))
        if json.loads(ws.recv())["type"] != "auth_ok":
            raise ConnectionError("Home Assistant did not accept HA_TOKEN")

        def supervisor(request_id: int, endpoint: str, method: str) -> dict:
            ws.send(
                json.dumps(
                    {
                        "id": request_id,
                        "type": "supervisor/api",
                        "endpoint": endpoint,
                        "method": method,
                    }
                )
            )
            reply = json.loads(ws.recv())
            if not reply["success"]:
                raise ConnectionError(
                    f"Home Assistant refused {endpoint}: {reply['error']['message']}"
                )
            result: dict = reply["result"]
            return result

        running = [
            addon["slug"]
            for addon in supervisor(1, "/addons", "get")["addons"]
            if addon["state"] == "started"
            and addon["slug"].endswith(("_bess_manager", "_bess_manager_beta"))
        ]
        if not running:
            raise ConnectionError("No running BESS Manager add-on found")
        info = supervisor(2, f"/addons/{running[0]}/info", "get")
        session = supervisor(3, "/ingress/session", "post")["session"]
    finally:
        ws.close()
    return HA_URL + info["ingress_url"].rstrip("/"), f"ingress_session={session}"


def fetch_live_debug(compact: bool = True) -> dict:
    """Fetch live debug data from running BESS instance and save to disk.

    Args:
        compact: If True (default), fetch compact export (latest schedule/snapshot,
            last 2000 log lines). If False, fetch full export (all schedules,
            snapshots, and complete log).

    Returns:
        Dict with file path and metadata (no inline content).
    """
    if not HA_URL or not HA_TOKEN:
        return {
            "error": "Set HA_URL and HA_TOKEN in the project .env file.",
            "example": "http://homeassistant.local:8123",
        }

    compact_param = "true" if compact else "false"
    url = HA_URL

    try:
        ssl_context = ssl.create_default_context()
        if os.environ.get("BESS_SKIP_SSL_VERIFY", "").lower() == "true":
            ssl_context.check_hostname = False
            ssl_context.verify_mode = ssl.CERT_NONE

        base_url, cookie = open_ingress_session(ssl_context)
        url = f"{base_url}/api/export-debug-data?compact={compact_param}"
        request = urllib.request.Request(
            url,
            headers={
                "Accept": "text/markdown, text/plain, */*",
                "Cookie": cookie,
                # Cloudflare refuses urllib's default client name
                "User-Agent": "bess-mcp-server",
            },
        )

        with urllib.request.urlopen(
            request, timeout=90, context=ssl_context
        ) as response:
            content = response.read().decode("utf-8")
            content_disposition = response.headers.get("Content-Disposition", "")

        # Extract filename from Content-Disposition header if present
        if "filename=" in content_disposition:
            filename = content_disposition.split("filename=")[-1].strip('"')
        else:
            timestamp = datetime.now().strftime("%Y-%m-%d-%H%M%S")
            filename = f"bess-debug-{timestamp}.md"

        # Always save to local log directory (the response can be tens of MB,
        # far too large to return inline via the MCP JSON-RPC protocol without
        # causing the server to hang on JSON serialization and pipe I/O)
        log_dir = get_log_dir()
        log_dir.mkdir(parents=True, exist_ok=True)
        local_path = log_dir / filename
        with open(local_path, "w", encoding="utf-8") as f:
            f.write(content)

        result = {
            "source": "live",
            "url": url,
            "filename": filename,
            "saved_to": str(local_path),
            "content_length": len(content),
            "line_count": content.count("\n") + 1,
            "hint": "Log saved to disk. Use read_debug_log, get_log_summary, or search_log to examine it.",
        }

        return result

    except urllib.error.HTTPError as e:
        return {
            "error": f"HTTP error {e.code}: {e.reason}",
            "url": url,
        }
    except urllib.error.URLError as e:
        return {
            "error": f"Connection failed: {e.reason}",
            "url": url,
            "hint": "Check that Home Assistant is running and HA_URL is correct",
        }
    except Exception as e:
        return {
            "error": f"Failed to fetch debug data: {e}",
            "url": url,
        }


def list_debug_logs() -> dict:
    """List available debug log files."""
    log_dir = get_log_dir()
    if not log_dir.exists():
        return {"error": f"Log directory not found: {log_dir}"}

    logs = []
    patterns = ["bess-debug-*.md", "bess-debug-*.log", "bess-debug-*.txt", "*.log"]

    for pattern in patterns:
        for log_file in log_dir.glob(pattern):
            stat = log_file.stat()
            logs.append(
                {
                    "filename": log_file.name,
                    "path": str(log_file),
                    "size_kb": round(stat.st_size / 1024, 1),
                    "modified": datetime.fromtimestamp(stat.st_mtime).isoformat(),
                }
            )

    # Sort by modified date, newest first
    logs.sort(key=lambda x: x["modified"], reverse=True)

    return {
        "log_directory": str(log_dir),
        "count": len(logs),
        "logs": logs,
    }


def read_debug_log(filename: str, max_lines: int = 5000) -> dict:
    """Read a debug log file.

    Args:
        filename: Name of the log file (or full path)
        max_lines: Maximum lines to return (default 5000)
    """
    log_dir = get_log_dir()

    # Try as filename in log dir first, then as full path
    log_path = log_dir / filename
    if not log_path.exists():
        log_path = Path(filename)

    if not log_path.exists():
        return {"error": f"Log file not found: {filename}"}

    try:
        with open(log_path, encoding="utf-8", errors="replace") as f:
            lines = f.readlines()

        total_lines = len(lines)
        truncated = total_lines > max_lines

        if truncated:
            # Return first and last portions
            head = lines[: max_lines // 2]
            tail = lines[-(max_lines // 2) :]
            content = (
                "".join(head)
                + f"\n\n... [{total_lines - max_lines} lines truncated] ...\n\n"
                + "".join(tail)
            )
        else:
            content = "".join(lines)

        return {
            "filename": log_path.name,
            "path": str(log_path),
            "total_lines": total_lines,
            "truncated": truncated,
            "content": content,
        }
    except Exception as e:
        return {"error": f"Failed to read log: {e}"}


def get_log_summary(filename: str) -> dict:
    """Extract key metrics and status from a BESS debug log.

    Args:
        filename: Name of the log file (or full path)
    """
    result = read_debug_log(filename, max_lines=50000)
    if "error" in result:
        return result

    content = result["content"]
    summary = {
        "filename": result["filename"],
        "total_lines": result["total_lines"],
    }

    # Extract optimization period
    period_match = re.search(r"Starting optimization for period (\d+)", content)
    if period_match:
        summary["optimization_period"] = int(period_match.group(1))

    # Extract savings
    savings_matches = re.findall(r"total_savings['\"]?: ([-\d.]+)", content)
    if savings_matches:
        summary["savings_values"] = [float(s) for s in savings_matches[-5:]]  # Last 5
        summary["latest_savings"] = float(savings_matches[-1])

    # Extract battery SOC
    soc_matches = re.findall(r"battery_soc['\"]?: ([\d.]+)", content)
    if soc_matches:
        summary["battery_soc_values"] = [float(s) for s in soc_matches[-5:]]
        summary["latest_soc"] = float(soc_matches[-1])

    # Extract strategic intents
    intent_matches = re.findall(r"strategic_intent['\"]?: ['\"]?(\w+)['\"]?", content)
    if intent_matches:
        intent_counts = {}
        for intent in intent_matches:
            intent_counts[intent] = intent_counts.get(intent, 0) + 1
        summary["intent_distribution"] = intent_counts

    # Extract errors and warnings
    errors = re.findall(r"(ERROR|Error|error)[:\s]+(.{0,200})", content)
    warnings = re.findall(r"(WARNING|Warning|warning)[:\s]+(.{0,200})", content)
    summary["error_count"] = len(errors)
    summary["warning_count"] = len(warnings)
    if errors:
        summary["sample_errors"] = [e[1].strip() for e in errors[:5]]
    if warnings:
        summary["sample_warnings"] = [w[1].strip() for w in warnings[:5]]

    # Extract observed vs strategic intent mismatches
    mismatches = re.findall(
        r"strategic_intent['\"]?: ['\"]?(\w+)['\"]?.*?observed_intent['\"]?: ['\"]?(\w+)['\"]?",
        content,
        re.DOTALL,
    )
    if mismatches:
        mismatch_count = sum(1 for s, o in mismatches if s != o)
        summary["intent_mismatches"] = mismatch_count

    # Extract price data
    price_matches = re.findall(r"spot_price['\"]?: ([\d.]+)", content)
    if price_matches:
        prices = [float(p) for p in price_matches]
        summary["price_range"] = {"min": min(prices), "max": max(prices)}

    # Extract TOU schedule info
    tou_matches = re.findall(r"TOU.*?(\d{2}:\d{2})-(\d{2}:\d{2})", content)
    if tou_matches:
        summary["tou_segments_found"] = len(tou_matches)

    return summary


def search_log(filename: str, pattern: str, context_lines: int = 2) -> dict:
    """Search for a pattern in a log file.

    Args:
        filename: Name of the log file (or full path)
        pattern: Regex pattern to search for
        context_lines: Number of lines of context around matches
    """
    result = read_debug_log(filename, max_lines=100000)
    if "error" in result:
        return result

    content = result["content"]
    lines = content.split("\n")

    try:
        regex = re.compile(pattern, re.IGNORECASE)
    except re.error as e:
        return {"error": f"Invalid regex pattern: {e}"}

    matches = []
    for i, line in enumerate(lines):
        if regex.search(line):
            start = max(0, i - context_lines)
            end = min(len(lines), i + context_lines + 1)
            context = lines[start:end]
            matches.append(
                {
                    "line_number": i + 1,
                    "match_line": line,
                    "context": "\n".join(context),
                }
            )

            # Limit to 50 matches
            if len(matches) >= 50:
                break

    return {
        "filename": result["filename"],
        "pattern": pattern,
        "match_count": len(matches),
        "truncated": len(matches) >= 50,
        "matches": matches,
    }


# MCP Protocol Implementation

TOOLS = [
    {
        "name": "fetch_live_debug",
        "description": "Fetch live debug data from running BESS instance via HTTP and save to disk. Requires BESS_URL to be configured. Returns file path and metadata; use read_debug_log/get_log_summary/search_log to examine content.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "compact": {
                    "type": "boolean",
                    "description": "If true (default), fetch compact export with only latest schedule/snapshot and last 2000 log lines. Set to false for full export.",
                    "default": True,
                },
            },
            "required": [],
        },
    },
    {
        "name": "list_debug_logs",
        "description": "List available BESS debug log files in the configured directory. Returns filename, size, and modification date for each log.",
        "inputSchema": {
            "type": "object",
            "properties": {},
            "required": [],
        },
    },
    {
        "name": "read_debug_log",
        "description": "Read the contents of a BESS debug log file. For large files, content is truncated with first and last portions preserved.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "filename": {
                    "type": "string",
                    "description": "Name of the log file (e.g., 'bess-debug-2026-01-28.md') or full path",
                },
                "max_lines": {
                    "type": "integer",
                    "description": "Maximum lines to return (default 5000)",
                    "default": 5000,
                },
            },
            "required": ["filename"],
        },
    },
    {
        "name": "get_log_summary",
        "description": "Extract key metrics from a BESS debug log: savings, SOC values, intent distribution, errors/warnings, price ranges, and intent mismatches.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "filename": {
                    "type": "string",
                    "description": "Name of the log file or full path",
                },
            },
            "required": ["filename"],
        },
    },
    {
        "name": "search_log",
        "description": "Search for a regex pattern in a BESS debug log. Returns matching lines with context.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "filename": {
                    "type": "string",
                    "description": "Name of the log file or full path",
                },
                "pattern": {
                    "type": "string",
                    "description": "Regex pattern to search for (case-insensitive)",
                },
                "context_lines": {
                    "type": "integer",
                    "description": "Lines of context around matches (default 2)",
                    "default": 2,
                },
            },
            "required": ["filename", "pattern"],
        },
    },
]


def handle_request(request: dict) -> dict:
    """Handle an MCP JSON-RPC request."""
    method = request.get("method", "")
    params = request.get("params", {})
    request_id = request.get("id")

    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "result": {
                "protocolVersion": "2024-11-05",
                "capabilities": {
                    "tools": {},
                },
                "serverInfo": {
                    "name": "bess-log-analyzer",
                    "version": "1.0.0",
                },
            },
        }

    elif method == "notifications/initialized":
        # No response needed for notifications
        return None

    elif method == "tools/list":
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "result": {
                "tools": TOOLS,
            },
        }

    elif method == "tools/call":
        tool_name = params.get("name", "")
        arguments = params.get("arguments", {})

        if tool_name == "fetch_live_debug":
            compact = arguments.get("compact", True)
            result = fetch_live_debug(compact=compact)
        elif tool_name == "list_debug_logs":
            result = list_debug_logs()
        elif tool_name == "read_debug_log":
            result = read_debug_log(
                arguments.get("filename", ""),
                arguments.get("max_lines", 5000),
            )
        elif tool_name == "get_log_summary":
            result = get_log_summary(arguments.get("filename", ""))
        elif tool_name == "search_log":
            result = search_log(
                arguments.get("filename", ""),
                arguments.get("pattern", ""),
                arguments.get("context_lines", 2),
            )
        else:
            return {
                "jsonrpc": "2.0",
                "id": request_id,
                "error": {
                    "code": -32601,
                    "message": f"Unknown tool: {tool_name}",
                },
            }

        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "result": {
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps(result, indent=2),
                    }
                ],
            },
        }

    else:
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "error": {
                "code": -32601,
                "message": f"Method not found: {method}",
            },
        }


def main():
    """Main MCP server loop - reads JSON-RPC from stdin, writes to stdout."""
    # Unbuffered output for real-time communication
    sys.stdout = open(sys.stdout.fileno(), mode="w", buffering=1)

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue

        try:
            request = json.loads(line)
        except json.JSONDecodeError as e:
            error_response = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {
                    "code": -32700,
                    "message": f"Parse error: {e}",
                },
            }
            print(json.dumps(error_response), flush=True)
            continue

        response = handle_request(request)
        if response is not None:
            print(json.dumps(response), flush=True)


if __name__ == "__main__":
    main()
