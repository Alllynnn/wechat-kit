#!/usr/bin/env node

"use strict";

const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");

const DEFAULT_TOKEN = process.env.WECHAT_KIT_TOKEN || process.env.ONEBOT_TOKEN || "MuseBot";
const DEFAULT_HOST = process.env.WECHAT_KIT_BRIDGE_HOST || "127.0.0.1:58080";
const DEFAULT_ENDPOINT = `ws://${DEFAULT_HOST}/ws?token=${encodeURIComponent(DEFAULT_TOKEN)}`;
const DEFAULT_PROBE_ENDPOINT = `http://${DEFAULT_HOST}/test_ws`;
const DEFAULT_ARCHIVE_DIR =
  process.env.WECHAT_KIT_ARCHIVE_DIR ||
  path.join(os.homedir(), "Documents", "mac", "wechat_chatter", "runtime", "group-messages");

const TIME_ZONE = "Asia/Shanghai";
const RECONNECT_DELAY_MS = 2_000;
const PROBE_INTERVAL_MS = 10_000;
const PROBE_TIMEOUT_MS = 2_000;
const DIRECTORY_REFRESH_MS = 10 * 60 * 1_000;
const RETENTION_DAYS = 7;
const RECENT_CACHE_LIMIT = 4096;

const TYPE_LABELS = {
  image: "[图片]",
  record: "[语音]",
  voice: "[语音]",
  video: "[视频]",
  face: "[动画表情]",
  file: "[文件]",
  share: "[分享]",
  sys: "[系统消息]",
  at: "[提及]",
};

function localDate(date) {
  return new Intl.DateTimeFormat("en-CA", {
    timeZone: TIME_ZONE,
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
  }).format(date);
}

function localTime(date) {
  return new Intl.DateTimeFormat("zh-CN", {
    timeZone: TIME_ZONE,
    hour12: false,
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  }).format(date);
}

function summarizeParts(parts) {
  if (!Array.isArray(parts)) return "";

  return parts
    .map((part) => {
      if (!part || typeof part !== "object") return "";
      const type = String(part.type || "unknown");
      const data =
        part.data && typeof part.data === "object" ? part.data : Object.create(null);

      if (type === "text") {
        const text = typeof data.text === "string" ? data.text : "";
        return text.startsWith("<") ? "[结构化消息]" : text;
      }

      return TYPE_LABELS[type] || `[${type}]`;
    })
    .filter(Boolean)
    .join(" ");
}

function resolveDisplayName(id, fallback, directory) {
  if (!id) return fallback || "";
  if (directory && directory.has(id)) {
    return directory.get(id);
  }
  if (fallback && fallback !== id) {
    return fallback;
  }
  return fallback || id;
}

function normalizeGroupEvent(event, observedAt = new Date(), directory = null) {
  if (!event || typeof event !== "object") return null;
  if (event.post_type !== "message") return null;
  if (event.message_type !== "group" || !event.group_id) return null;

  const sender =
    event.sender && typeof event.sender === "object"
      ? event.sender
      : Object.create(null);
  const eventDate = Number.isFinite(Number(event.time))
    ? new Date(Number(event.time))
    : observedAt;

  const groupId = String(event.group_id);
  const userId = String(event.user_id || sender.user_id || "");
  const rawNick = String(sender.nickname || "");
  const rawGroup = String(event.group_name || "");

  const record = {
    version: 1,
    observed_at: observedAt.toISOString(),
    event_time: eventDate.toISOString(),
    local_time: localTime(eventDate),
    group_id: groupId,
    user_id: userId,
    sender_nickname: resolveDisplayName(userId, rawNick, directory),
    message_id: String(event.message_id || ""),
    message_types: Array.isArray(event.message)
      ? event.message.map((part) => String(part?.type || "unknown"))
      : [],
    content: summarizeParts(event.message),
  };

  const groupName = resolveDisplayName(groupId, rawGroup, directory);
  if (groupName && groupName !== groupId) {
    record.group_name = groupName;
  }

  return record;
}

function extractRecallEvent(event, recentMessages, observedAt = new Date(), directory = null) {
  if (!event || typeof event !== "object") return null;
  if (event.post_type !== "message") return null;

  const rawXml = String(event.raw_message || "");
  const msgType = Number(event.msg_type || 0);
  const isRevoke =
    msgType === 10002 &&
    (rawXml.includes("revokemsg") || rawXml.includes("<newmsgid>"));
  if (!isRevoke) return null;

  const idMatch = /<newmsgid>\s*([^<\s]+)\s*<\/newmsgid>/i.exec(rawXml);
  const msgMatch = /<replacemsg>(?:<!\[CDATA\[)?([\s\S]*?)(?:\]\]>)?<\/replacemsg>/i.exec(rawXml);
  const recalledId = idMatch ? idMatch[1].trim() : "";
  const notice = msgMatch ? msgMatch[1].trim() : "撤回了一条消息";
  if (!recalledId) return null;

  const original = recentMessages ? recentMessages.get(recalledId) : null;
  const groupId = String(event.group_id || original?.group_id || "");
  const userId = String(original?.user_id || event.user_id || "");
  const groupName = resolveDisplayName(
    groupId,
    String(event.group_name || original?.group_name || ""),
    directory,
  );
  const senderName = resolveDisplayName(
    userId,
    String(original?.sender_nickname || event.sender?.nickname || ""),
    directory,
  );

  return {
    version: 1,
    observed_at: observedAt.toISOString(),
    local_time: localTime(observedAt),
    group_id: groupId,
    group_name: groupName || undefined,
    user_id: userId,
    sender_nickname: senderName,
    recalled_message_id: recalledId,
    recalled_content: original ? original.content : "",
    original_event_time: original ? original.event_time : "",
    notice,
  };
}

function createRecentMessageCache(limit = RECENT_CACHE_LIMIT) {
  const map = new Map();
  return {
    remember(event, directory = null) {
      if (!event || event.post_type !== "message") return;
      const msgId = String(event.message_id || "");
      if (!msgId || Number(event.msg_type || 0) === 10002) return;
      const content = summarizeParts(event.message) || String(event.show_content || "");
      if (!content) return;

      const groupId = String(event.group_id || "");
      const userId = String(event.user_id || event.sender?.user_id || "");
      const eventDate = Number.isFinite(Number(event.time))
        ? new Date(Number(event.time))
        : new Date();

      if (map.has(msgId)) map.delete(msgId);
      map.set(msgId, {
        group_id: groupId,
        group_name: resolveDisplayName(groupId, String(event.group_name || ""), directory),
        user_id: userId,
        sender_nickname: resolveDisplayName(
          userId,
          String(event.sender?.nickname || ""),
          directory,
        ),
        content,
        event_time: eventDate.toISOString(),
      });
      while (map.size > limit) {
        const oldestKey = map.keys().next().value;
        map.delete(oldestKey);
      }
    },
    get(msgId) {
      return map.get(String(msgId)) || null;
    },
  };
}

function applyContactDirectoryPayload(payload, directory) {
  if (!payload || typeof payload !== "object" || !directory) return 0;
  const data = payload.data && typeof payload.data === "object" ? payload.data : payload;
  const lists = [];
  if (Array.isArray(data.contacts)) lists.push(data.contacts);
  if (Array.isArray(data.groups)) lists.push(data.groups);
  if (Array.isArray(data.friends)) lists.push(data.friends);
  if (Array.isArray(data)) lists.push(data);

  let updated = 0;
  for (const list of lists) {
    for (const item of list) {
      if (!item || typeof item !== "object") continue;
      const id = String(item.wxid || item.username || item.user_id || item.group_id || item.id || "");
      const name = String(
        item.remark || item.display_name || item.nickname || item.nick_name || item.name || "",
      ).trim();
      if (id && name && name !== id) {
        directory.set(id, name);
        updated += 1;
      }
    }
  }
  return updated;
}

function appendJsonLine(file, record) {
  const dir = path.dirname(file);
  fs.mkdirSync(dir, { recursive: true, mode: 0o700 });
  fs.chmodSync(dir, 0o700);

  const descriptor = fs.openSync(
    file,
    fs.constants.O_APPEND | fs.constants.O_CREAT | fs.constants.O_WRONLY,
    0o600,
  );
  try {
    fs.writeSync(descriptor, `${JSON.stringify(record)}\n`);
  } finally {
    fs.closeSync(descriptor);
  }
  fs.chmodSync(file, 0o600);
  return file;
}

function appendRecord(record, archiveDir = DEFAULT_ARCHIVE_DIR) {
  const file = path.join(
    archiveDir,
    `${localDate(new Date(record.event_time))}.jsonl`,
  );
  return appendJsonLine(file, record);
}

function appendRecallRecord(record, archiveDir = DEFAULT_ARCHIVE_DIR) {
  const file = path.join(archiveDir, "recalls.jsonl");
  return appendJsonLine(file, record);
}

function readArchiveRecords(file) {
  const records = [];
  const malformedLines = [];

  fs.readFileSync(file, "utf8")
    .split("\n")
    .forEach((line, index) => {
      if (!line) return;
      try {
        records.push(JSON.parse(line));
      } catch {
        malformedLines.push(index + 1);
      }
    });

  return { records, malformedLines };
}

function showArchive(date, archiveDir = DEFAULT_ARCHIVE_DIR) {
  const file = path.join(archiveDir, `${date}.jsonl`);
  if (!fs.existsSync(file)) {
    process.stdout.write(`${date} 暂无已归档群聊消息。\n`);
    return;
  }

  const { records, malformedLines } = readArchiveRecords(file);

  for (const record of records) {
    const sender = record.sender_nickname || record.user_id || "未知发送者";
    const groupLabel = record.group_name || record.group_id;
    const content = record.content || "[无可显示文本]";
    process.stdout.write(
      `[${record.local_time}] ${sender} · ${groupLabel}: ${content}\n`,
    );
  }

  if (malformedLines.length > 0) {
    process.stderr.write(
      `${file}: skipped malformed line(s): ${malformedLines.join(", ")}\n`,
    );
  }
}

function pruneArchives(
  archiveDir = DEFAULT_ARCHIVE_DIR,
  now = new Date(),
  retentionDays = RETENTION_DAYS,
) {
  if (!fs.existsSync(archiveDir)) return [];

  const cutoff = localDate(
    new Date(now.getTime() - (retentionDays - 1) * 24 * 60 * 60 * 1_000),
  );
  const removed = [];

  for (const entry of fs.readdirSync(archiveDir, { withFileTypes: true })) {
    const match = /^(\d{4}-\d{2}-\d{2})\.jsonl$/.exec(entry.name);
    if (!entry.isFile() || !match || match[1] >= cutoff) continue;
    const file = path.join(archiveDir, entry.name);
    fs.unlinkSync(file);
    removed.push(file);
  }

  return removed;
}

function isMatchingProbe(event, nonce) {
  return (
    Boolean(nonce) &&
    event?.post_type === "group_listener_probe" &&
    event?.nonce === nonce
  );
}

function startListener({
  endpoint = DEFAULT_ENDPOINT,
  probeEndpoint = DEFAULT_PROBE_ENDPOINT,
  archiveDir = DEFAULT_ARCHIVE_DIR,
} = {}) {
  const contactDirectory = new Map();
  const recentCache = createRecentMessageCache();

  let websocket;
  let reconnectTimer;
  let probeInterval;
  let directoryInterval;
  let probeTimeout;
  let pendingProbe;
  let stopping = false;
  let persistenceFailed = false;

  const clearTimers = () => {
    if (probeInterval) clearInterval(probeInterval);
    if (directoryInterval) clearInterval(directoryInterval);
    if (probeTimeout) clearTimeout(probeTimeout);
    probeInterval = undefined;
    directoryInterval = undefined;
    probeTimeout = undefined;
    pendingProbe = undefined;
  };

  const closeForReconnect = (reason) => {
    process.stderr.write(`${new Date().toISOString()} ${reason}\n`);
    if (websocket && websocket.readyState < WebSocket.CLOSING) {
      websocket.close();
    }
  };

  const requestContactDirectory = () => {
    if (!websocket || websocket.readyState !== WebSocket.OPEN) return;
    try {
      websocket.send(
        JSON.stringify({
          action: "get_contact_directory",
          params: {},
          echo: "kit-contact-directory",
        }),
      );
    } catch {
      // ignore transient ws send error
    }
  };

  const sendOwnershipProbe = async () => {
    if (
      stopping ||
      pendingProbe ||
      !websocket ||
      websocket.readyState !== WebSocket.OPEN
    ) {
      return;
    }

    const nonce = `${Date.now()}-${Math.random().toString(36).slice(2)}`;
    pendingProbe = nonce;

    try {
      const response = await fetch(probeEndpoint, {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({
          post_type: "group_listener_probe",
          nonce,
        }),
      });
      if (!response.ok) {
        throw new Error(`HTTP ${response.status}`);
      }
    } catch (error) {
      pendingProbe = undefined;
      closeForReconnect(`ownership probe failed: ${error.message}`);
      return;
    }

    probeTimeout = setTimeout(() => {
      if (pendingProbe !== nonce) return;
      pendingProbe = undefined;
      closeForReconnect("ownership probe missed; reconnecting");
    }, PROBE_TIMEOUT_MS);
  };

  const connect = () => {
    websocket = new WebSocket(endpoint);

    websocket.addEventListener("open", () => {
      try {
        pruneArchives(archiveDir);
      } catch (error) {
        process.stderr.write(
          `${new Date().toISOString()} archive cleanup failed: ${error.message}\n`,
        );
      }
      process.stdout.write(
        `${new Date().toISOString()} group listener connected\n`,
      );
      requestContactDirectory();
      void sendOwnershipProbe();
      probeInterval = setInterval(sendOwnershipProbe, PROBE_INTERVAL_MS);
      directoryInterval = setInterval(requestContactDirectory, DIRECTORY_REFRESH_MS);
    });

    websocket.addEventListener("message", (messageEvent) => {
      let event;
      try {
        event = JSON.parse(String(messageEvent.data));
      } catch (error) {
        process.stderr.write(
          `${new Date().toISOString()} invalid websocket event: ${error.message}\n`,
        );
        return;
      }

      if (isMatchingProbe(event, pendingProbe)) {
        pendingProbe = undefined;
        if (probeTimeout) clearTimeout(probeTimeout);
        probeTimeout = undefined;
        return;
      }

      if (event?.echo === "kit-contact-directory") {
        applyContactDirectoryPayload(event, contactDirectory);
        return;
      }

      // 1. Check for recall (anti-recall capture)
      const recall = extractRecallEvent(event, recentCache, new Date(), contactDirectory);
      if (recall) {
        try {
          appendRecallRecord(recall, archiveDir);
        } catch (error) {
          process.stderr.write(
            `${new Date().toISOString()} recall archive write failed: ${error.message}\n`,
          );
        }
        return;
      }

      // 2. Cache recent messages (group & private) for anti-recall lookup
      recentCache.remember(event, contactDirectory);

      // 3. Archive group messages
      const record = normalizeGroupEvent(event, new Date(), contactDirectory);
      if (!record) return;

      try {
        appendRecord(record, archiveDir);
      } catch (error) {
        if (persistenceFailed) return;
        persistenceFailed = true;
        stopping = true;
        clearTimers();
        process.exitCode = 1;
        process.stderr.write(
          `${new Date().toISOString()} archive write failed; exiting: ${error.message}\n`,
        );
        if (websocket.readyState < WebSocket.CLOSING) websocket.close();
        setTimeout(() => process.exit(1), 50);
      }
    });

    websocket.addEventListener("error", () => {
      process.stderr.write(
        `${new Date().toISOString()} group listener websocket error\n`,
      );
    });

    websocket.addEventListener("close", () => {
      clearTimers();
      if (stopping) return;
      process.stderr.write(
        `${new Date().toISOString()} group listener disconnected; retrying\n`,
      );
      reconnectTimer = setTimeout(connect, RECONNECT_DELAY_MS);
    });
  };

  const stop = () => {
    stopping = true;
    clearTimers();
    if (reconnectTimer) clearTimeout(reconnectTimer);
    if (websocket && websocket.readyState < WebSocket.CLOSING) websocket.close();
    setTimeout(() => process.exit(0), 50);
  };

  process.once("SIGINT", stop);
  process.once("SIGTERM", stop);
  connect();
}

function main(argv) {
  if (argv[0] === "--show") {
    showArchive(argv[1] || localDate(new Date()));
    return;
  }
  startListener();
}

if (require.main === module) {
  main(process.argv.slice(2));
}

module.exports = {
  appendRecallRecord,
  appendRecord,
  applyContactDirectoryPayload,
  createRecentMessageCache,
  extractRecallEvent,
  isMatchingProbe,
  localDate,
  normalizeGroupEvent,
  pruneArchives,
  readArchiveRecords,
  showArchive,
  summarizeParts,
};
