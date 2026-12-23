"""联系人管理 — 加载、缓存、模糊匹配"""

import os
import re
import sqlite3


_contact_names = None  # {username: display_name}
_contact_full = None   # [{username, nick_name, remark}]
_self_username = None


def _load_contacts_from(db_path):
    names = {}
    full = []
    conn = sqlite3.connect(db_path)
    try:
        for r in conn.execute("SELECT username, nick_name, remark FROM contact").fetchall():
            uname, nick, remark = r
            display = remark if remark else nick if nick else uname
            names[uname] = display
            full.append({'username': uname, 'nick_name': nick or '', 'remark': remark or ''})
    finally:
        conn.close()
    return names, full


def get_contact_names(cache, decrypted_dir):
    global _contact_names, _contact_full
    if _contact_names is not None:
        return _contact_names

    pre_decrypted = os.path.join(decrypted_dir, "contact", "contact.db")
    if os.path.exists(pre_decrypted):
        try:
            _contact_names, _contact_full = _load_contacts_from(pre_decrypted)
            return _contact_names
        except Exception:
            pass

    path = cache.get(os.path.join("contact", "contact.db"))
    if path:
        try:
            _contact_names, _contact_full = _load_contacts_from(path)
            return _contact_names
        except Exception:
            pass

    return {}


def get_contact_full(cache, decrypted_dir):
    global _contact_full
    if _contact_full is None:
        get_contact_names(cache, decrypted_dir)
    return _contact_full or []


def get_contact_nicknames(cache, decrypted_dir):
    """返回 {username: nick_name}（仅取对方微信自身昵称，不含私下备注 remark）。"""
    out = {}
    for item in get_contact_full(cache, decrypted_dir):
        uname = str(item.get('username') or '').strip()
        nick = str(item.get('nick_name') or '').strip()
        if uname and nick and nick != uname and not nick.startswith('wxid_'):
            out[uname] = nick
    return out


def parse_chatroom_group_nicknames(ext_buffer):
    """解析 chat_room.ext_buffer protobuf，提取 {username: group_nickname}（对方在本群设置的群昵称）。"""
    if not ext_buffer:
        return {}
    buf = bytes(ext_buffer)
    result = {}

    def _read_varint(data, pos):
        val = 0
        shift = 0
        while pos < len(data):
            b = data[pos]
            pos += 1
            val |= (b & 0x7F) << shift
            if not (b & 0x80):
                return val, pos
            shift += 7
            if shift > 63:
                return None, pos
        return None, pos

    def _iter_fields(data):
        pos = 0
        while pos < len(data):
            tag, pos = _read_varint(data, pos)
            if tag is None:
                break
            fnum, wt = tag >> 3, tag & 7
            if wt == 0:
                val, pos = _read_varint(data, pos)
                if val is None:
                    break
                yield fnum, wt, val
            elif wt == 1:
                if pos + 8 > len(data):
                    break
                yield fnum, wt, data[pos:pos + 8]
                pos += 8
            elif wt == 2:
                length, pos = _read_varint(data, pos)
                if length is None or pos + length > len(data):
                    break
                yield fnum, wt, data[pos:pos + length]
                pos += length
            elif wt == 5:
                if pos + 4 > len(data):
                    break
                yield fnum, wt, data[pos:pos + 4]
                pos += 4
            else:
                break

    for fnum, wt, val in _iter_fields(buf):
        if fnum != 1 or wt != 2:
            continue
        uname = ''
        gname = ''
        for sf, swt, sval in _iter_fields(val):
            if swt != 2:
                continue
            if sf == 1:
                uname = sval.decode('utf-8', errors='ignore').strip()
            elif sf == 2:
                gname = sval.decode('utf-8', errors='ignore').strip()
        if uname and gname and gname != uname and not gname.startswith('wxid_'):
            result[uname] = gname
    return result


def resolve_username(chat_name, cache, decrypted_dir):
    names = get_contact_names(cache, decrypted_dir)
    if chat_name in names or chat_name.startswith('wxid_') or '@chatroom' in chat_name:
        return chat_name
    chat_lower = chat_name.lower()
    for uname, display in names.items():
        if chat_lower == display.lower():
            return uname
    for uname, display in names.items():
        if chat_lower in display.lower():
            return uname
    return None


def get_self_username(db_dir, cache, decrypted_dir):
    global _self_username
    if _self_username:
        return _self_username
    if not db_dir:
        return ''
    names = get_contact_names(cache, decrypted_dir)
    account_dir = os.path.basename(os.path.dirname(db_dir))
    candidates = [account_dir]
    m = re.fullmatch(r'(.+)_([0-9a-fA-F]{4,})', account_dir)
    if m:
        candidates.insert(0, m.group(1))
    for candidate in candidates:
        if candidate and candidate in names:
            _self_username = candidate
            return _self_username
    return ''


def get_group_members(chatroom_username, cache, decrypted_dir):
    """获取群聊成员列表。

    通过 contact.db 的 chatroom_member 关联表查询。

    Returns:
        dict: {'members': [...], 'owner': str}
        每个 member: {'username': ..., 'nick_name': ..., 'remark': ..., 'display_name': ...}
    """
    pre_decrypted = os.path.join(decrypted_dir, "contact", "contact.db")
    if os.path.exists(pre_decrypted):
        db_path = pre_decrypted
    else:
        db_path = cache.get(os.path.join("contact", "contact.db"))

    if not db_path:
        return {'members': [], 'owner': ''}

    names = get_contact_names(cache, decrypted_dir)
    conn = sqlite3.connect(db_path)
    try:
        # 1. 找到 chatroom 的 contact.id
        row = conn.execute("SELECT id FROM contact WHERE username = ?", (chatroom_username,)).fetchone()
        if not row:
            return {'members': [], 'owner': ''}
        room_id = row[0]

        # 2. 获取群主及本群 ext_buffer 群昵称
        owner = ''
        owner_wxid = ''
        group_nicknames = {}
        owner_row = conn.execute(
            "SELECT owner, ext_buffer FROM chat_room WHERE id = ?", (room_id,)
        ).fetchone()
        if owner_row:
            if owner_row[0]:
                owner_wxid = owner_row[0]
                owner = names.get(owner_wxid, owner_wxid)
            if owner_row[1]:
                group_nicknames = parse_chatroom_group_nicknames(owner_row[1])

        # 3. 获取成员 ID 列表
        member_ids = [r[0] for r in conn.execute(
            "SELECT member_id FROM chatroom_member WHERE room_id = ?", (room_id,)
        ).fetchall()]
        if not member_ids:
            return {'members': [], 'owner': owner}

        # 4. 批量查询成员信息
        placeholders = ','.join('?' * len(member_ids))
        members = []
        for uid, username, nick, remark in conn.execute(
            f"SELECT id, username, nick_name, remark FROM contact WHERE id IN ({placeholders})",
            member_ids
        ):
            g_nick = group_nicknames.get(username, '')
            display = remark if remark else nick if nick else username
            at_name = g_nick if g_nick else (nick if nick else '')
            members.append({
                'username': username,
                'nick_name': nick or '',
                'remark': remark or '',
                'group_nickname': g_nick,
                'at_display_name': at_name,
                'display_name': display,
            })

        # 按 display_name 排序，群主排最前
        members.sort(key=lambda m: (0 if m['username'] == owner_wxid else 1, m['display_name']))

        return {'members': members, 'owner': owner}
    finally:
        conn.close()


def get_contact_detail(username, cache, decrypted_dir):
    """获取联系人详情。

    Returns:
        dict or None: 联系人详细信息
    """
    pre_decrypted = os.path.join(decrypted_dir, "contact", "contact.db")
    if os.path.exists(pre_decrypted):
        db_path = pre_decrypted
    else:
        db_path = cache.get(os.path.join("contact", "contact.db"))
    if not db_path:
        return None

    conn = sqlite3.connect(db_path)
    try:
        row = conn.execute(
            "SELECT username, nick_name, remark, alias, description, "
            "small_head_url, big_head_url, verify_flag, local_type "
            "FROM contact WHERE username = ?",
            (username,)
        ).fetchone()
        if not row:
            return None
        uname, nick, remark, alias, desc, small_url, big_url, verify, ltype = row
        return {
            'username': uname,
            'nick_name': nick or '',
            'remark': remark or '',
            'alias': alias or '',
            'description': desc or '',
            'avatar': small_url or big_url or '',
            'verify_flag': verify or 0,
            'local_type': ltype,
            'is_group': '@chatroom' in uname,
            'is_subscription': uname.startswith('gh_'),
        }
    finally:
        conn.close()


def display_name_for_username(username, names, db_dir, cache, decrypted_dir):
    if not username:
        return ''
    if username == get_self_username(db_dir, cache, decrypted_dir):
        return 'me'
    return names.get(username, username)
