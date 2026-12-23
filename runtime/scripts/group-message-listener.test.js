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
  extractAppMsgSummary,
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
  summarizeRecordItems,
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

test("extractAppMsgSummary parses quote (57), merged forward (19), file (6), link (5), miniapp (33), finder (51)", () => {
  // 57: quote reply referencing plain text
  const quoteXml = `<msg><appmsg><title>好的收到</title><type>57</type><refermsg><type>1</type><displayname>Alice</displayname><content>下午三点开会</content></refermsg></appmsg></msg>`;
  assert.equal(extractAppMsgSummary(quoteXml), '[引用 Alice: "下午三点开会"] 好的收到');

  // 57: quote reply referencing image
  const quoteImgXml = `<msg><appmsg><title>这张图不错</title><type>57</type><refermsg><type>3</type><displayname>Bob</displayname><content></content></refermsg></appmsg></msg>`;
  assert.equal(extractAppMsgSummary(quoteImgXml), '[引用 Bob: "[图片]"] 这张图不错');

  // 19: merged forward chat record with >6 items
  const itemsXml = Array.from({ length: 7 }, (_, i) =>
    `<dataitem datatype="1"><sourcename>成员${i + 1}</sourcename><datadesc>消息${i + 1}</datadesc></dataitem>`,
  ).join("");
  const escapedRecord = `&lt;recordinfo&gt;${itemsXml.replace(/</g, "&lt;").replace(/>/g, "&gt;")}&lt;/recordinfo&gt;`;
  const fwdXml = `<msg><appmsg><title>项目讨论记录</title><type>19</type><recorditem>${escapedRecord}</recorditem></appmsg></msg>`;
  const fwdSummary = extractAppMsgSummary(fwdXml);
  assert.match(fwdSummary, /^\[合并转发: 项目讨论记录 \| 成员1: 消息1 \| .*…共7条\]$/);
  assert.match(summarizeRecordItems(escapedRecord), /成员6: 消息6 …共7条$/);

  // 6: file with size
  const fileXml = `<msg><appmsg><title>方案.pdf</title><type>6</type><appattach><totallen>204800</totallen></appattach></appmsg></msg>`;
  assert.equal(extractAppMsgSummary(fileXml), "[文件: 方案.pdf (200.0KB)]");

  // 5: link / OA article
  const linkXml = `<msg><appmsg><title>架构设计指南</title><des>核心要点总结</des><type>5</type><url>https://example.com/article</url></appmsg></msg>`;
  assert.equal(
    extractAppMsgSummary(linkXml),
    "[链接: 架构设计指南] 核心要点总结 https://example.com/article",
  );

  // 33: mini-program card
  const miniXml = `<msg><appmsg><title>在线文档</title><type>33</type><sourcedisplayname>协作工具</sourcedisplayname></appmsg></msg>`;
  assert.equal(extractAppMsgSummary(miniXml), "[小程序: 协作工具 - 在线文档]");

  // 51: finder / channels share
  const finderXml = `<msg><appmsg><type>51</type><finderFeed><nickname>技术频道</nickname><desc>新品演示</desc></finderFeed></appmsg></msg>`;
  assert.equal(extractAppMsgSummary(finderXml), "[视频号: 技术频道 - 新品演示]");
});

test("summarizeParts and normalizeInboxEvent enrich file segments and raw_message XML", () => {
  assert.equal(
    summarizeParts([{ type: "file", data: { name: "report.xlsx", size: 1536 } }]),
    "[文件: report.xlsx (1.5KB)]",
  );

  const rec = normalizeInboxEvent(
    {
      post_type: "message",
      message_type: "group",
      group_id: "demo@chatroom",
      user_id: "wxid_alice",
      message_id: "3001",
      msg_type: 49,
      time: Date.parse("2026-12-10T08:00:00.000Z"),
      sender: { user_id: "wxid_alice", nickname: "Alice" },
      message: [{ type: "file", data: {} }],
      raw_message:
        "<msg><appmsg><title>需求清单.docx</title><type>6</type><appattach><totallen>1048576</totallen></appattach></appmsg></msg>",
    },
    new Date("2026-12-10T08:00:01.000Z"),
    new Map([["demo@chatroom", "项目群"]]),
  );
  assert.ok(rec);
  assert.equal(rec.content, "[文件: 需求清单.docx (1.0MB)]");
});
