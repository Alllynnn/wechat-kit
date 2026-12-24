"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const test = require("node:test");

const {
  appendRecallRecord,
  appendRecord,
  applyContactDirectoryPayload,
  createRecentMessageCache,
  extractRecallEvent,
  insertInboxEvent,
  isMatchingProbe,
  normalizeGroupEvent,
  normalizeInboxEvent,
  openInboxDb,
  pruneArchives,
  pruneInboxEvents,
  readArchiveRecords,
  summarizeParts,
} = require("./group-message-listener");

test("ignores private messages", () => {
  assert.equal(
    normalizeGroupEvent({
      post_type: "message",
      message_type: "private",
      user_id: "private-user",
    }),
    null,
  );
});

test("normalizes a group message with contact directory enrichment", () => {
  const dir = new Map([
    ["example@chatroom", "研发交流群"],
    ["wxid_member", "张三(备注)"],
  ]);
  const event = {
    post_type: "message",
    message_type: "group",
    group_id: "example@chatroom",
    user_id: "wxid_member",
    message_id: "message-1",
    time: Date.parse("2026-07-29T12:30:00.000Z"),
    sender: { user_id: "wxid_member", nickname: "wxid_member" },
    message: [
      { type: "text", data: { text: "你好" } },
      { type: "image", data: { text: "<msg>secret</msg>", media: [1, 2] } },
    ],
    msgsource: "<sensitive />",
    raw_message: "raw sensitive value",
  };

  const result = normalizeGroupEvent(
    event,
    new Date("2026-07-29T12:31:00.000Z"),
    dir,
  );

  assert.deepEqual(result.message_types, ["text", "image"]);
  assert.equal(result.content, "你好 [图片]");
  assert.equal(result.sender_nickname, "张三(备注)");
  assert.equal(result.group_name, "研发交流群");
  assert.equal("msgsource" in result, false);
  assert.equal("raw_message" in result, false);
});

test("captures anti-recall event with cached original message", (context) => {
  const directory = new Map([
    ["example@chatroom", "项目群"],
    ["wxid_alice", "Alice"],
  ]);
  const cache = createRecentMessageCache(10);

  cache.remember(
    {
      post_type: "message",
      message_type: "group",
      group_id: "example@chatroom",
      user_id: "wxid_alice",
      message_id: "987654321",
      time: Date.parse("2026-12-08T10:00:00.000Z"),
      sender: { user_id: "wxid_alice", nickname: "Alice" },
      message: [{ type: "text", data: { text: "发错群了赶紧撤回" } }],
    },
    directory,
  );

  const recall = extractRecallEvent(
    {
      post_type: "message",
      message_type: "group",
      group_id: "example@chatroom",
      msg_type: 10002,
      raw_message:
        '<sysmsg type="revokemsg"><revokemsg><newmsgid>987654321</newmsgid><replacemsg><![CDATA["Alice"撤回了一条消息]]></replacemsg></revokemsg></sysmsg>',
    },
    cache,
    new Date("2026-12-08T10:00:05.000Z"),
    directory,
  );

  assert.ok(recall);
  assert.equal(recall.recalled_message_id, "987654321");
  assert.equal(recall.recalled_content, "发错群了赶紧撤回");
  assert.equal(recall.group_name, "项目群");
  assert.equal(recall.sender_nickname, "Alice");

  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "recall-test-"));
  context.after(() => fs.rmSync(tmp, { recursive: true, force: true }));
  const file = appendRecallRecord(recall, tmp);
  assert.equal(fs.existsSync(file), true);
  assert.equal(JSON.parse(fs.readFileSync(file, "utf8")).recalled_content, "发错群了赶紧撤回");
});

test("applies contact directory payload cleanly", () => {
  const dir = new Map();
  const count = applyContactDirectoryPayload(
    {
      data: {
        contacts: [{ wxid: "wxid_1", remark: "老板", nickname: "Bob" }],
        groups: [{ group_id: "123@chatroom", name: "核心群" }],
      },
    },
    dir,
  );
  assert.equal(count, 2);
  assert.equal(dir.get("wxid_1"), "老板");
  assert.equal(dir.get("123@chatroom"), "核心群");
});

test("summarizes structured text without writing XML", () => {
  assert.equal(
    summarizeParts([{ type: "text", data: { text: "<msg>secret</msg>" } }]),
    "[结构化消息]",
  );
});

test("writes JSONL archives with private permissions", (context) => {
  const directory = fs.mkdtempSync(path.join(os.tmpdir(), "group-listener-test-"));
  context.after(() => fs.rmSync(directory, { recursive: true, force: true }));

  const file = appendRecord(
    {
      event_time: "2026-07-29T12:30:00.000Z",
      content: "test",
    },
    directory,
  );

  if (process.platform !== "win32") {
    const mode = fs.statSync(file).mode & 0o777;
    assert.equal(mode, 0o600);
  }
  assert.equal(JSON.parse(fs.readFileSync(file, "utf8")).content, "test");
});

test("reads valid records around a malformed JSONL line", (context) => {
  const directory = fs.mkdtempSync(path.join(os.tmpdir(), "group-listener-test-"));
  context.after(() => fs.rmSync(directory, { recursive: true, force: true }));
  const file = path.join(directory, "archive.jsonl");
  fs.writeFileSync(
    file,
    '{"content":"first"}\n{"content":\n{"content":"last"}\n',
  );

  const result = readArchiveRecords(file);

  assert.deepEqual(
    result.records.map((record) => record.content),
    ["first", "last"],
  );
  assert.deepEqual(result.malformedLines, [2]);
});

test("recognizes only the listener's current ownership probe", () => {
  assert.equal(
    isMatchingProbe(
      { post_type: "group_listener_probe", nonce: "expected" },
      "expected",
    ),
    true,
  );
  assert.equal(
    isMatchingProbe(
      { post_type: "group_listener_probe", nonce: "other" },
      "expected",
    ),
    false,
  );
});

test("prunes only archives older than the retention window", (context) => {
  const directory = fs.mkdtempSync(path.join(os.tmpdir(), "group-listener-test-"));
  context.after(() => fs.rmSync(directory, { recursive: true, force: true }));
  fs.writeFileSync(path.join(directory, "2026-07-22.jsonl"), "{}\n");
  fs.writeFileSync(path.join(directory, "2026-07-23.jsonl"), "{}\n");
  fs.writeFileSync(path.join(directory, "recalls.jsonl"), "{}\n");

  const removed = pruneArchives(
    directory,
    new Date("2026-07-29T12:00:00.000Z"),
    7,
  );

  assert.deepEqual(removed, [path.join(directory, "2026-07-22.jsonl")]);
  assert.equal(fs.existsSync(path.join(directory, "2026-07-23.jsonl")), true);
  assert.equal(fs.existsSync(path.join(directory, "recalls.jsonl")), true);
});

test("normalizes self-sent filehelper command for inbox.db", () => {
  const rec = normalizeInboxEvent(
    {
      post_type: "message",
      message_type: "private",
      self_id: "wxid_owner",
      from_wxid: "wxid_owner",
      to_wxid: "filehelper",
      user_id: "wxid_owner",
      is_self: true,
      message_id: "1001",
      msg_type: 1,
      time: Date.parse("2026-12-08T10:00:00.000Z"),
      sender: { user_id: "wxid_owner", nickname: "Owner" },
      message: [{ type: "text", data: { text: "#ai 帮我总结今天群聊" } }],
    },
    new Date("2026-12-08T10:00:01.000Z"),
    new Map(),
  );

  assert.ok(rec);
  assert.equal(rec.is_self, true);
  assert.equal(rec.chat_id, "filehelper");
  assert.equal(rec.chat_name, "文件传输助手");
  assert.equal(rec.content, "#ai 帮我总结今天群聊");
  assert.equal(rec.message_type, "private");
});

test("normalizes self-sent group command and deduplicates in SQLite inbox.db", (context) => {
  const dir = new Map([["ai@chatroom", "我的AI助手群"]]);
  const rec = normalizeInboxEvent(
    {
      post_type: "message",
      message_type: "group",
      self_id: "wxid_owner",
      from_wxid: "wxid_owner",
      to_wxid: "ai@chatroom",
      group_id: "ai@chatroom",
      user_id: "wxid_owner",
      is_self: true,
      message_id: "2002",
      msg_type: 1,
      time: Date.parse("2026-12-08T10:05:00.000Z"),
      message: [{ type: "text", data: { text: "#ai 明天上午10点提醒我开会" } }],
    },
    new Date("2026-12-08T10:05:01.000Z"),
    dir,
  );
  assert.equal(rec.chat_id, "ai@chatroom");
  assert.equal(rec.chat_name, "我的AI助手群");
  assert.equal(rec.is_self, true);

  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "inbox-db-test-"));
  const dbPath = path.join(tmp, "inbox.db");
  const db = openInboxDb(dbPath);
  assert.ok(db, "node:sqlite should be available");
  context.after(() => {
    try {
      db.close();
    } catch {
      // ignore
    }
    fs.rmSync(tmp, { recursive: true, force: true });
  });

  const id1 = insertInboxEvent(db, rec);
  const id2 = insertInboxEvent(db, rec);
  assert.equal(id1, 1);
  assert.equal(id2, null, "duplicate message_id + chat_id + event_time must be ignored");

  const rec2 = { ...rec, message_id: "2003", content: "#ai 第二条" };
  const id3 = insertInboxEvent(db, rec2);
  assert.ok(id3 > id1);

  const removed = pruneInboxEvents(db, 1);
  assert.equal(removed, 1);
  const rows = db.prepare("SELECT id, content FROM inbox_events ORDER BY id ASC").all();
  assert.equal(rows.length, 1);
  assert.equal(rows[0].id, id3);
});
