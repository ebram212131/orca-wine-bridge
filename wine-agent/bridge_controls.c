/*
 * bridge_controls.c — Win32 / CommCtrl cross-process inspection, layout rects,
 * password masking, and RemoteMem session caching.
 */

#include "bridge.h"

#define RMEM_CACHE_SLOTS 8

static RemoteMem g_rmem_cache[RMEM_CACHE_SLOTS];

static void rmem_free_slot(RemoteMem *rm) {
    if (rm->hProc) {
        if (rm->remoteBuf) VirtualFreeEx(rm->hProc, rm->remoteBuf, 0, MEM_RELEASE);
        CloseHandle(rm->hProc);
    }
    memset(rm, 0, sizeof(*rm));
}

RemoteMem *rmem_get(DWORD pid) {
    if (!pid) return NULL;
    DWORD now = GetTickCount();
    int emptyIdx = -1;
    int oldestIdx = 0;
    DWORD oldestTick = 0xFFFFFFFF;

    for (int i = 0; i < RMEM_CACHE_SLOTS; i++) {
        RemoteMem *rm = &g_rmem_cache[i];
        if (rm->pid == pid && rm->hProc && rm->remoteBuf) {
            if (WaitForSingleObject(rm->hProc, 0) == WAIT_TIMEOUT) {
                rm->lastUsedTick = now;
                return rm;
            }
            rmem_free_slot(rm);
        }
        if (!rm->hProc && emptyIdx < 0) {
            emptyIdx = i;
        }
        if (rm->hProc && rm->lastUsedTick < oldestTick) {
            oldestTick = rm->lastUsedTick;
            oldestIdx = i;
        }
    }

    int slot = (emptyIdx >= 0) ? emptyIdx : oldestIdx;
    rmem_free_slot(&g_rmem_cache[slot]);

    RemoteMem *rm = &g_rmem_cache[slot];
    rm->hProc = OpenProcess(
        PROCESS_VM_OPERATION | PROCESS_VM_READ | PROCESS_VM_WRITE | PROCESS_QUERY_INFORMATION,
        FALSE, pid);
    if (!rm->hProc) return NULL;
    IsWow64Process(rm->hProc, &rm->isWow64);
    rm->remoteSize = 4096;
    rm->remoteBuf = VirtualAllocEx(rm->hProc, NULL, rm->remoteSize, MEM_COMMIT | MEM_RESERVE, PAGE_READWRITE);
    if (!rm->remoteBuf) {
        CloseHandle(rm->hProc);
        memset(rm, 0, sizeof(*rm));
        return NULL;
    }
    rm->pid = pid;
    rm->lastUsedTick = now;
    return rm;
}

void rmem_cleanup_all(void) {
    for (int i = 0; i < RMEM_CACHE_SLOTS; i++) {
        rmem_free_slot(&g_rmem_cache[i]);
    }
}

static void client_rect_to_screen(HWND hwnd, RECT *rc) {
    MapWindowPoints(hwnd, HWND_DESKTOP, (LPPOINT)rc, 2);
}

static BOOL get_listview_col_header(HWND hwndHdr, RemoteMem *rm, int col, wchar_t *out, int outChars) {
    out[0] = L'\0';
    if (!hwndHdr || !IsWindow(hwndHdr) || !rm || !rm->remoteBuf) return FALSE;
    wchar_t *remoteText = (wchar_t *)((BYTE *)rm->remoteBuf + RMEM_TEXT_OFF);
    wchar_t zero = L'\0';
    WriteProcessMemory(rm->hProc, remoteText, &zero, sizeof(wchar_t), NULL);

    if (rm->isWow64) {
        HDITEMW_32 hdi;
        memset(&hdi, 0, sizeof(hdi));
        hdi.mask = HDI_TEXT;
        hdi.pszText = (DWORD)(ULONG_PTR)remoteText;
        hdi.cchTextMax = RMEM_TEXT_CHARS;
        WriteProcessMemory(rm->hProc, rm->remoteBuf, &hdi, sizeof(hdi), NULL);
    } else {
        HDITEMW hdi;
        memset(&hdi, 0, sizeof(hdi));
        hdi.mask = HDI_TEXT;
        hdi.pszText = remoteText;
        hdi.cchTextMax = RMEM_TEXT_CHARS;
        WriteProcessMemory(rm->hProc, rm->remoteBuf, &hdi, sizeof(hdi), NULL);
    }

    DWORD_PTR res = 0;
    if (!SendMessageTimeoutW(hwndHdr, HDM_GETITEMW, (WPARAM)col, (LPARAM)rm->remoteBuf,
                             SMTO_ABORTIFHUNG, 150, &res) || !res) {
        return FALSE;
    }
    int toRead = (outChars < RMEM_TEXT_CHARS) ? outChars : RMEM_TEXT_CHARS;
    if (ReadProcessMemory(rm->hProc, remoteText, out, (size_t)toRead * sizeof(wchar_t), NULL)) {
        out[outChars - 1] = L'\0';
        return out[0] != L'\0';
    }
    return FALSE;
}

static BOOL get_listview_subitem(HWND hwnd, RemoteMem *rm, int item, int subitem, wchar_t *out, int outChars) {
    out[0] = L'\0';
    if (!rm || !rm->remoteBuf) return FALSE;
    wchar_t *remoteText = (wchar_t *)((BYTE *)rm->remoteBuf + RMEM_TEXT_OFF);
    wchar_t zero = L'\0';
    WriteProcessMemory(rm->hProc, remoteText, &zero, sizeof(wchar_t), NULL);

    if (rm->isWow64) {
        LVITEMW_32 lvi;
        memset(&lvi, 0, sizeof(lvi));
        lvi.mask = LVIF_TEXT;
        lvi.iItem = item;
        lvi.iSubItem = subitem;
        lvi.pszText = (DWORD)(ULONG_PTR)remoteText;
        lvi.cchTextMax = RMEM_TEXT_CHARS;
        WriteProcessMemory(rm->hProc, rm->remoteBuf, &lvi, sizeof(lvi), NULL);
    } else {
        LVITEMW lvi;
        memset(&lvi, 0, sizeof(lvi));
        lvi.mask = LVIF_TEXT;
        lvi.iItem = item;
        lvi.iSubItem = subitem;
        lvi.pszText = remoteText;
        lvi.cchTextMax = RMEM_TEXT_CHARS;
        WriteProcessMemory(rm->hProc, rm->remoteBuf, &lvi, sizeof(lvi), NULL);
    }

    DWORD_PTR res = 0;
    SendMessageTimeoutW(hwnd, LVM_GETITEMTEXTW, (WPARAM)item, (LPARAM)rm->remoteBuf,
                        SMTO_ABORTIFHUNG, 150, &res);
    int toRead = (outChars < RMEM_TEXT_CHARS) ? outChars : RMEM_TEXT_CHARS;
    if (ReadProcessMemory(rm->hProc, remoteText, out, (size_t)toRead * sizeof(wchar_t), NULL)) {
        out[outChars - 1] = L'\0';
        return out[0] != L'\0';
    }
    return FALSE;
}

static BOOL query_listview_item(HWND hwnd, DWORD pid, int idx, ControlProps *props) {
    DWORD_PTR count = 0;
    SendMessageTimeoutW(hwnd, LVM_GETITEMCOUNT, 0, 0, SMTO_ABORTIFHUNG, 150, &count);
    if (idx < 0 || (DWORD_PTR)idx >= count) return FALSE;

    props->role = ROLE_SYSTEM_LISTITEM;
    props->posIdx = idx + 1;
    props->posTotal = (int)count;

    DWORD_PTR istate = 0;
    SendMessageTimeoutW(hwnd, LVM_GETITEMSTATE, (WPARAM)idx,
                        LVIS_SELECTED | LVIS_FOCUSED | LVIS_STATEIMAGEMASK,
                        SMTO_ABORTIFHUNG, 150, &istate);
    LONG st = STATE_SYSTEM_FOCUSABLE;
    if (istate & LVIS_SELECTED) st |= STATE_SYSTEM_SELECTED;
    if (istate & LVIS_FOCUSED) st |= STATE_SYSTEM_FOCUSED;

    DWORD_PTR exStyle = 0;
    SendMessageTimeoutW(hwnd, LVM_GETEXTENDEDLISTVIEWSTYLE, 0, 0, SMTO_ABORTIFHUNG, 150, &exStyle);
    if (exStyle & LVS_EX_CHECKBOXES) {
        UINT chk = ((UINT)istate & LVIS_STATEIMAGEMASK) >> 12;
        if (chk == 2) st |= STATE_SYSTEM_CHECKED;
    }
    props->states = st;

    RemoteMem *rm = rmem_get(pid);
    if (!rm) return FALSE;

    get_listview_subitem(hwnd, rm, idx, 0, props->name, 512);
    props->haveName = TRUE;

    HWND hwndHdr = NULL;
    DWORD_PTR hdrRes = 0;
    if (SendMessageTimeoutW(hwnd, LVM_GETHEADER, 0, 0, SMTO_ABORTIFHUNG, 150, &hdrRes)) {
        hwndHdr = (HWND)(ULONG_PTR)hdrRes;
    }
    int ncols = 1;
    if (hwndHdr && IsWindow(hwndHdr)) {
        DWORD_PTR hc = 0;
        if (SendMessageTimeoutW(hwndHdr, HDM_GETITEMCOUNT, 0, 0, SMTO_ABORTIFHUNG, 150, &hc) && hc > 1) {
            ncols = (int)(hc > 12 ? 12 : hc);
        }
    }

    props->value[0] = L'\0';
    for (int col = 1; col < ncols; col++) {
        wchar_t cell[256] = L"";
        if (!get_listview_subitem(hwnd, rm, idx, col, cell, 256) || !cell[0]) continue;
        if (props->value[0]) append_wbuf(props->value, 1024, L", ");
        wchar_t colName[128] = L"";
        if (hwndHdr && get_listview_col_header(hwndHdr, rm, col, colName, 128) && colName[0]) {
            append_wbuf(props->value, 1024, colName);
            append_wbuf(props->value, 1024, L": ");
        }
        append_wbuf(props->value, 1024, cell);
    }
    if (props->value[0]) props->haveVal = TRUE;

    RECT irc;
    memset(&irc, 0, sizeof(irc));
    irc.left = LVIR_BOUNDS;
    WriteProcessMemory(rm->hProc, rm->remoteBuf, &irc, sizeof(irc), NULL);
    DWORD_PTR rres = 0;
    if (SendMessageTimeoutW(hwnd, LVM_GETITEMRECT, (WPARAM)idx, (LPARAM)rm->remoteBuf,
                            SMTO_ABORTIFHUNG, 100, &rres) && rres) {
        if (ReadProcessMemory(rm->hProc, rm->remoteBuf, &irc, sizeof(irc), NULL)) {
            client_rect_to_screen(hwnd, &irc);
            props->itemRect = irc;
            props->haveRect = TRUE;
        }
    }
    return TRUE;
}

static BOOL query_listbox_item(HWND hwnd, int idx, ControlProps *props) {
    DWORD_PTR count = 0;
    SendMessageTimeoutW(hwnd, LB_GETCOUNT, 0, 0, SMTO_ABORTIFHUNG, 150, &count);
    if (idx < 0 || (DWORD_PTR)idx >= count) return FALSE;

    props->role = ROLE_SYSTEM_LISTITEM;
    props->posIdx = idx + 1;
    props->posTotal = (int)count;

    LONG st = STATE_SYSTEM_FOCUSABLE;
    DWORD_PTR sel = 0;
    SendMessageTimeoutW(hwnd, LB_GETSEL, (WPARAM)idx, 0, SMTO_ABORTIFHUNG, 150, &sel);
    DWORD_PTR cur = (DWORD_PTR)-1;
    SendMessageTimeoutW(hwnd, LB_GETCURSEL, 0, 0, SMTO_ABORTIFHUNG, 150, &cur);
    if ((int)sel > 0 || (int)cur == idx) st |= STATE_SYSTEM_SELECTED | STATE_SYSTEM_FOCUSED;
    props->states = st;

    props->name[0] = L'\0';
    LONG style = GetWindowLongW(hwnd, GWL_STYLE);
    BOOL isOwnerDrawNoStr = ((style & (LBS_OWNERDRAWFIXED | LBS_OWNERDRAWVARIABLE)) != 0) &&
                            ((style & LBS_HASSTRINGS) == 0);
    if (!isOwnerDrawNoStr) {
        if (IsWindowUnicode(hwnd)) {
            DWORD_PTR tlen = 0;
            SendMessageTimeoutW(hwnd, LB_GETTEXTLEN, (WPARAM)idx, 0, SMTO_ABORTIFHUNG, 150, &tlen);
            if (tlen > 0 && tlen < 512) {
                SendMessageTimeoutW(hwnd, LB_GETTEXT, (WPARAM)idx, (LPARAM)props->name, SMTO_ABORTIFHUNG, 150, &tlen);
                props->name[511] = L'\0';
            }
        } else {
            DWORD_PTR tlen = 0;
            SendMessageTimeoutA(hwnd, LB_GETTEXTLEN, (WPARAM)idx, 0, SMTO_ABORTIFHUNG, 150, &tlen);
            if (tlen > 0 && tlen < 512) {
                char abuf[512];
                abuf[0] = '\0';
                SendMessageTimeoutA(hwnd, LB_GETTEXT, (WPARAM)idx, (LPARAM)abuf, SMTO_ABORTIFHUNG, 150, &tlen);
                abuf[511] = '\0';
                MultiByteToWideChar(CP_ACP, 0, abuf, -1, props->name, 512);
                props->name[511] = L'\0';
            }
        }
    }
    if (props->name[0]) props->haveName = TRUE;

    RECT irc;
    memset(&irc, 0, sizeof(irc));
    DWORD_PTR rres = 0;
    if (SendMessageTimeoutW(hwnd, LB_GETITEMRECT, (WPARAM)idx, (LPARAM)&irc,
                            SMTO_ABORTIFHUNG, 100, &rres) && (LONG_PTR)rres != LB_ERR) {
        client_rect_to_screen(hwnd, &irc);
        props->itemRect = irc;
        props->haveRect = TRUE;
    }
    return TRUE;
}

static BOOL query_tab_item(HWND hwnd, DWORD pid, int idx, ControlProps *props) {
    DWORD_PTR count = 0;
    SendMessageTimeoutW(hwnd, TCM_GETITEMCOUNT, 0, 0, SMTO_ABORTIFHUNG, 150, &count);
    if (idx < 0 || (DWORD_PTR)idx >= count) return FALSE;

    props->role = ROLE_SYSTEM_PAGETAB;
    props->posIdx = idx + 1;
    props->posTotal = (int)count;

    DWORD_PTR cur = (DWORD_PTR)-1;
    SendMessageTimeoutW(hwnd, TCM_GETCURSEL, 0, 0, SMTO_ABORTIFHUNG, 150, &cur);
    props->states = STATE_SYSTEM_FOCUSABLE | (((int)cur == idx) ? (STATE_SYSTEM_SELECTED | STATE_SYSTEM_FOCUSED) : 0);

    RemoteMem *rm = rmem_get(pid);
    if (!rm) return FALSE;
    wchar_t *remoteText = (wchar_t *)((BYTE *)rm->remoteBuf + RMEM_TEXT_OFF);
    wchar_t zero = L'\0';
    WriteProcessMemory(rm->hProc, remoteText, &zero, sizeof(wchar_t), NULL);

    if (rm->isWow64) {
        TCITEMW_32 tci;
        memset(&tci, 0, sizeof(tci));
        tci.mask = TCIF_TEXT;
        tci.pszText = (DWORD)(ULONG_PTR)remoteText;
        tci.cchTextMax = RMEM_TEXT_CHARS;
        WriteProcessMemory(rm->hProc, rm->remoteBuf, &tci, sizeof(tci), NULL);
    } else {
        TCITEMW tci;
        memset(&tci, 0, sizeof(tci));
        tci.mask = TCIF_TEXT;
        tci.pszText = remoteText;
        tci.cchTextMax = RMEM_TEXT_CHARS;
        WriteProcessMemory(rm->hProc, rm->remoteBuf, &tci, sizeof(tci), NULL);
    }

    DWORD_PTR res = 0;
    SendMessageTimeoutW(hwnd, TCM_GETITEMW, (WPARAM)idx, (LPARAM)rm->remoteBuf, SMTO_ABORTIFHUNG, 150, &res);
    if (ReadProcessMemory(rm->hProc, remoteText, props->name, 512 * sizeof(wchar_t), NULL)) {
        props->name[511] = L'\0';
    } else {
        props->name[0] = L'\0';
    }
    props->haveName = TRUE;

    RECT irc;
    memset(&irc, 0, sizeof(irc));
    DWORD_PTR rres = 0;
    if (SendMessageTimeoutW(hwnd, TCM_GETITEMRECT, (WPARAM)idx, (LPARAM)rm->remoteBuf,
                            SMTO_ABORTIFHUNG, 100, &rres) && rres) {
        if (ReadProcessMemory(rm->hProc, rm->remoteBuf, &irc, sizeof(irc), NULL)) {
            client_rect_to_screen(hwnd, &irc);
            props->itemRect = irc;
            props->haveRect = TRUE;
        }
    }
    return TRUE;
}

static BOOL query_treeview_item(HWND hwnd, DWORD pid, HTREEITEM hItem, ControlProps *props) {
    if (!hItem) return FALSE;
    props->role = ROLE_SYSTEM_OUTLINEITEM;

    RemoteMem *rm = rmem_get(pid);
    if (!rm) return FALSE;
    wchar_t *remoteText = (wchar_t *)((BYTE *)rm->remoteBuf + RMEM_TEXT_OFF);
    wchar_t zero = L'\0';
    WriteProcessMemory(rm->hProc, remoteText, &zero, sizeof(wchar_t), NULL);

    UINT itemState = 0;
    int cChildren = 0;

    if (rm->isWow64) {
        TVITEMW_32 tvi;
        memset(&tvi, 0, sizeof(tvi));
        tvi.mask = TVIF_TEXT | TVIF_STATE | TVIF_CHILDREN | TVIF_HANDLE;
        tvi.hItem = (DWORD)(ULONG_PTR)hItem;
        tvi.stateMask = TVIS_EXPANDED | TVIS_SELECTED;
        tvi.pszText = (DWORD)(ULONG_PTR)remoteText;
        tvi.cchTextMax = RMEM_TEXT_CHARS;
        WriteProcessMemory(rm->hProc, rm->remoteBuf, &tvi, sizeof(tvi), NULL);
        DWORD_PTR res = 0;
        if (SendMessageTimeoutW(hwnd, TVM_GETITEMW, 0, (LPARAM)rm->remoteBuf, SMTO_ABORTIFHUNG, 150, &res) && res) {
            ReadProcessMemory(rm->hProc, rm->remoteBuf, &tvi, sizeof(tvi), NULL);
            itemState = tvi.state;
            cChildren = tvi.cChildren;
        }
    } else {
        TVITEMW tvi;
        memset(&tvi, 0, sizeof(tvi));
        tvi.mask = TVIF_TEXT | TVIF_STATE | TVIF_CHILDREN | TVIF_HANDLE;
        tvi.hItem = hItem;
        tvi.stateMask = TVIS_EXPANDED | TVIS_SELECTED;
        tvi.pszText = remoteText;
        tvi.cchTextMax = RMEM_TEXT_CHARS;
        WriteProcessMemory(rm->hProc, rm->remoteBuf, &tvi, sizeof(tvi), NULL);
        DWORD_PTR res = 0;
        if (SendMessageTimeoutW(hwnd, TVM_GETITEMW, 0, (LPARAM)rm->remoteBuf, SMTO_ABORTIFHUNG, 150, &res) && res) {
            ReadProcessMemory(rm->hProc, rm->remoteBuf, &tvi, sizeof(tvi), NULL);
            itemState = tvi.state;
            cChildren = tvi.cChildren;
        }
    }

    if (ReadProcessMemory(rm->hProc, remoteText, props->name, 512 * sizeof(wchar_t), NULL)) {
        props->name[511] = L'\0';
    } else {
        props->name[0] = L'\0';
    }
    props->haveName = TRUE;

    LONG st = STATE_SYSTEM_FOCUSABLE;
    if (itemState & TVIS_SELECTED) st |= STATE_SYSTEM_SELECTED | STATE_SYSTEM_FOCUSED;
    if (cChildren > 0) {
        st |= (itemState & TVIS_EXPANDED) ? STATE_SYSTEM_EXPANDED : STATE_SYSTEM_COLLAPSED;
    }
    props->states = st;

    /* Item rect (TVM_GETITEMRECT takes HTREEITEM stored at start of RECT) */
    RECT irc;
    memset(&irc, 0, sizeof(irc));
    memcpy(&irc, &hItem, sizeof(hItem));
    WriteProcessMemory(rm->hProc, rm->remoteBuf, &irc, sizeof(irc), NULL);
    DWORD_PTR rres = 0;
    if (SendMessageTimeoutW(hwnd, TVM_GETITEMRECT, (WPARAM)TRUE, (LPARAM)rm->remoteBuf,
                            SMTO_ABORTIFHUNG, 100, &rres) && rres) {
        if (ReadProcessMemory(rm->hProc, rm->remoteBuf, &irc, sizeof(irc), NULL)) {
            client_rect_to_screen(hwnd, &irc);
            props->itemRect = irc;
            props->haveRect = TRUE;
        }
    }

    int lvl = 1;
    HTREEITEM p = hItem;
    for (int guard = 0; guard < 32; guard++) {
        DWORD_PTR parentRes = 0;
        if (!SendMessageTimeoutW(hwnd, TVM_GETNEXTITEM, TVGN_PARENT, (LPARAM)p, SMTO_ABORTIFHUNG, 100, &parentRes) || !parentRes) {
            break;
        }
        p = (HTREEITEM)parentRes;
        lvl++;
    }
    props->posLevel = lvl;

    int prevCount = 0;
    HTREEITEM sib = hItem;
    for (int guard = 0; guard < 200; guard++) {
        DWORD_PTR r = 0;
        if (!SendMessageTimeoutW(hwnd, TVM_GETNEXTITEM, TVGN_PREVIOUS, (LPARAM)sib, SMTO_ABORTIFHUNG, 100, &r) || !r) break;
        sib = (HTREEITEM)r;
        prevCount++;
    }
    int nextCount = 0;
    sib = hItem;
    for (int guard = 0; guard < 200; guard++) {
        DWORD_PTR r = 0;
        if (!SendMessageTimeoutW(hwnd, TVM_GETNEXTITEM, TVGN_NEXT, (LPARAM)sib, SMTO_ABORTIFHUNG, 100, &r) || !r) break;
        sib = (HTREEITEM)r;
        nextCount++;
    }
    props->posIdx = prevCount + 1;
    props->posTotal = prevCount + 1 + nextCount;
    return TRUE;
}

static BOOL query_toolbar_button(HWND hwnd, DWORD pid, int idx, ControlProps *props) {
    DWORD_PTR count = 0;
    SendMessageTimeoutW(hwnd, TB_BUTTONCOUNT, 0, 0, SMTO_ABORTIFHUNG, 150, &count);
    if (idx < 0 || (DWORD_PTR)idx >= count) return FALSE;

    RemoteMem *rm = rmem_get(pid);
    if (!rm) return FALSE;

    int idCmd = 0;
    BYTE fsState = 0;
    BYTE fsStyle = 0;

    DWORD_PTR res = 0;
    if (!SendMessageTimeoutW(hwnd, TB_GETBUTTON, (WPARAM)idx, (LPARAM)rm->remoteBuf,
                             SMTO_ABORTIFHUNG, 150, &res) || !res) {
        return FALSE;
    }

    if (rm->isWow64) {
        TBBUTTON_32 tb;
        if (!ReadProcessMemory(rm->hProc, rm->remoteBuf, &tb, sizeof(tb), NULL)) return FALSE;
        idCmd = tb.idCommand;
        fsState = tb.fsState;
        fsStyle = tb.fsStyle;
    } else {
        TBBUTTON tb;
        if (!ReadProcessMemory(rm->hProc, rm->remoteBuf, &tb, sizeof(tb), NULL)) return FALSE;
        idCmd = tb.idCommand;
        fsState = tb.fsState;
        fsStyle = tb.fsStyle;
    }

    props->posIdx = idx + 1;
    props->posTotal = (int)count;

    if (fsStyle & BTNS_SEP) {
        props->role = ROLE_SYSTEM_SEPARATOR;
        props->states = 0;
        wcscpy(props->name, L"Separator");
        props->haveName = TRUE;
    } else {
        props->role = ROLE_SYSTEM_PUSHBUTTON;
        LONG st = STATE_SYSTEM_FOCUSABLE;
        if (!(fsState & TBSTATE_ENABLED)) st |= STATE_SYSTEM_UNAVAILABLE;
        if (fsState & TBSTATE_CHECKED) st |= STATE_SYSTEM_CHECKED;
        if (fsState & TBSTATE_PRESSED) st |= STATE_SYSTEM_PRESSED;
        props->states = st;

        wchar_t zero = L'\0';
        WriteProcessMemory(rm->hProc, rm->remoteBuf, &zero, sizeof(wchar_t), NULL);
        DWORD_PTR tres = 0;
        SendMessageTimeoutW(hwnd, TB_GETBUTTONTEXTW, (WPARAM)idCmd, (LPARAM)rm->remoteBuf,
                            SMTO_ABORTIFHUNG, 150, &tres);
        if ((LONG_PTR)tres > 0) {
            if (ReadProcessMemory(rm->hProc, rm->remoteBuf, props->name, 512 * sizeof(wchar_t), NULL)) {
                props->name[511] = L'\0';
                props->haveName = TRUE;
            }
        }
    }

    RECT irc;
    memset(&irc, 0, sizeof(irc));
    DWORD_PTR rres = 0;
    if (SendMessageTimeoutW(hwnd, TB_GETITEMRECT, (WPARAM)idx, (LPARAM)rm->remoteBuf,
                            SMTO_ABORTIFHUNG, 100, &rres) && rres) {
        if (ReadProcessMemory(rm->hProc, rm->remoteBuf, &irc, sizeof(irc), NULL)) {
            client_rect_to_screen(hwnd, &irc);
            props->itemRect = irc;
            props->haveRect = TRUE;
        }
    }
    return TRUE;
}

static BOOL query_header_item(HWND hwnd, DWORD pid, int idx, ControlProps *props) {
    DWORD_PTR count = 0;
    SendMessageTimeoutW(hwnd, HDM_GETITEMCOUNT, 0, 0, SMTO_ABORTIFHUNG, 150, &count);
    if (idx < 0 || (DWORD_PTR)idx >= count) return FALSE;

    RemoteMem *rm = rmem_get(pid);
    if (!rm) return FALSE;

    props->role = ROLE_SYSTEM_COLUMNHEADER;
    props->posIdx = idx + 1;
    props->posTotal = (int)count;
    if (get_listview_col_header(hwnd, rm, idx, props->name, 512)) {
        props->haveName = TRUE;
    }

    RECT irc;
    memset(&irc, 0, sizeof(irc));
    DWORD_PTR rres = 0;
    if (SendMessageTimeoutW(hwnd, HDM_GETITEMRECT, (WPARAM)idx, (LPARAM)rm->remoteBuf,
                            SMTO_ABORTIFHUNG, 100, &rres) && rres) {
        if (ReadProcessMemory(rm->hProc, rm->remoteBuf, &irc, sizeof(irc), NULL)) {
            client_rect_to_screen(hwnd, &irc);
            props->itemRect = irc;
            props->haveRect = TRUE;
        }
    }
    return TRUE;
}

wchar_t *read_edit_text(HWND hwnd, DWORD *sel_start, DWORD *sel_end) {
    *sel_start = 0;
    *sel_end = 0;
    DWORD_PTR res = 0;
    SendMessageTimeoutW(hwnd, EM_GETSEL, (WPARAM)sel_start, (LPARAM)sel_end,
                        SMTO_ABORTIFHUNG, 150, &res);
    DWORD_PTR len = 0;
    if (!SendMessageTimeoutW(hwnd, WM_GETTEXTLENGTH, 0, 0, SMTO_ABORTIFHUNG, 150, &len)) {
        return NULL;
    }
    if (len > 65535) len = 65535;

    LONG style = GetWindowLongW(hwnd, GWL_STYLE);
    DWORD_PTR pwChar = 0;
    SendMessageTimeoutW(hwnd, EM_GETPASSWORDCHAR, 0, 0, SMTO_ABORTIFHUNG, 100, &pwChar);
    if ((style & ES_PASSWORD) || pwChar != 0) {
        wchar_t *masked = (wchar_t *)malloc(((size_t)len + 2) * sizeof(wchar_t));
        if (!masked) return NULL;
        for (DWORD_PTR i = 0; i < len; i++) masked[i] = L'*';
        masked[len] = L'\0';
        return masked;
    }

    wchar_t *text = (wchar_t *)malloc(((size_t)len + 2) * sizeof(wchar_t));
    if (!text) return NULL;
    text[0] = L'\0';
    DWORD_PTR copied = 0;
    SendMessageTimeoutW(hwnd, WM_GETTEXT, (WPARAM)(len + 1), (LPARAM)text,
                        SMTO_ABORTIFHUNG, 200, &copied);
    text[len + 1] = L'\0';
    return text;
}

BOOL inspect_win32_control(HWND hwnd, const wchar_t *cls, DWORD pid,
                           LONG idChild, ULONG_PTR itemHandle,
                           ControlProps *props) {
    if (_wcsicmp(cls, L"SysListView32") == 0 && idChild > 0) {
        return query_listview_item(hwnd, pid, (int)(idChild - 1), props);
    }
    if ((_wcsicmp(cls, L"ListBox") == 0 || _wcsicmp(cls, L"ComboLBox") == 0) && idChild > 0) {
        return query_listbox_item(hwnd, (int)(idChild - 1), props);
    }
    if (_wcsicmp(cls, L"SysTabControl32") == 0 && idChild > 0) {
        return query_tab_item(hwnd, pid, (int)(idChild - 1), props);
    }
    if (_wcsicmp(cls, L"SysTreeView32") == 0 && (itemHandle != 0 || idChild > 0)) {
        HTREEITEM hItem = itemHandle ? (HTREEITEM)itemHandle : (HTREEITEM)(ULONG_PTR)idChild;
        return query_treeview_item(hwnd, pid, hItem, props);
    }
    if (_wcsicmp(cls, L"ToolbarWindow32") == 0) {
        if (idChild > 0) {
            return query_toolbar_button(hwnd, pid, (int)(idChild - 1), props);
        }
        props->role = ROLE_SYSTEM_TOOLBAR;
        return TRUE;
    }
    if (_wcsicmp(cls, L"SysHeader32") == 0) {
        if (idChild > 0) {
            return query_header_item(hwnd, pid, (int)(idChild - 1), props);
        }
        props->role = ROLE_SYSTEM_COLUMNHEADER;
        return TRUE;
    }
    if (_wcsicmp(cls, L"ReBarWindow32") == 0 && idChild == CHILDID_SELF) {
        props->role = ROLE_SYSTEM_TOOLBAR;
        return TRUE;
    }
    if (_wcsicmp(cls, L"ComboBox") == 0 && idChild == CHILDID_SELF) {
        DWORD_PTR count = 0, cur = (DWORD_PTR)-1, dropped = 0;
        SendMessageTimeoutW(hwnd, CB_GETCOUNT, 0, 0, SMTO_ABORTIFHUNG, 150, &count);
        SendMessageTimeoutW(hwnd, CB_GETCURSEL, 0, 0, SMTO_ABORTIFHUNG, 150, &cur);
        SendMessageTimeoutW(hwnd, CB_GETDROPPEDSTATE, 0, 0, SMTO_ABORTIFHUNG, 150, &dropped);
        props->role = ROLE_SYSTEM_COMBOBOX;
        props->states |= STATE_SYSTEM_FOCUSABLE;
        props->states |= dropped ? STATE_SYSTEM_EXPANDED : STATE_SYSTEM_COLLAPSED;
        if ((int)cur >= 0 && (DWORD_PTR)cur < count) {
            props->posIdx = (int)cur + 1;
            props->posTotal = (int)count;
            LONG cstyle = GetWindowLongW(hwnd, GWL_STYLE);
            BOOL cOwnerDrawNoStr = ((cstyle & (CBS_OWNERDRAWFIXED | CBS_OWNERDRAWVARIABLE)) != 0) &&
                                   ((cstyle & CBS_HASSTRINGS) == 0);
            if (!cOwnerDrawNoStr) {
                if (IsWindowUnicode(hwnd)) {
                    DWORD_PTR tlen = 0;
                    SendMessageTimeoutW(hwnd, CB_GETLBTEXTLEN, cur, 0, SMTO_ABORTIFHUNG, 150, &tlen);
                    if (tlen > 0 && tlen < 1024) {
                        SendMessageTimeoutW(hwnd, CB_GETLBTEXT, cur, (LPARAM)props->value, SMTO_ABORTIFHUNG, 150, &tlen);
                        props->value[1023] = L'\0';
                        props->haveVal = TRUE;
                    }
                } else {
                    DWORD_PTR tlen = 0;
                    SendMessageTimeoutA(hwnd, CB_GETLBTEXTLEN, cur, 0, SMTO_ABORTIFHUNG, 150, &tlen);
                    if (tlen > 0 && tlen < 512) {
                        char abuf[512];
                        abuf[0] = '\0';
                        SendMessageTimeoutA(hwnd, CB_GETLBTEXT, cur, (LPARAM)abuf, SMTO_ABORTIFHUNG, 150, &tlen);
                        abuf[511] = '\0';
                        MultiByteToWideChar(CP_ACP, 0, abuf, -1, props->value, 1024);
                        props->value[1023] = L'\0';
                        props->haveVal = TRUE;
                    }
                }
            }
        }
        return TRUE;
    }
    if (_wcsicmp(cls, L"Button") == 0 && idChild == CHILDID_SELF) {
        LONG style = GetWindowLongW(hwnd, GWL_STYLE) & BS_TYPEMASK;
        DWORD_PTR chk = 0;
        if (style == BS_CHECKBOX || style == BS_AUTOCHECKBOX || style == BS_3STATE || style == BS_AUTO3STATE) {
            props->role = ROLE_SYSTEM_CHECKBUTTON;
            SendMessageTimeoutW(hwnd, BM_GETCHECK, 0, 0, SMTO_ABORTIFHUNG, 150, &chk);
            if (chk == BST_CHECKED) props->states |= STATE_SYSTEM_CHECKED;
            else if (chk == BST_INDETERMINATE) props->states |= STATE_SYSTEM_MIXED;
            else props->states &= ~STATE_SYSTEM_CHECKED;
        } else if (style == BS_RADIOBUTTON || style == BS_AUTORADIOBUTTON) {
            props->role = ROLE_SYSTEM_RADIOBUTTON;
            SendMessageTimeoutW(hwnd, BM_GETCHECK, 0, 0, SMTO_ABORTIFHUNG, 150, &chk);
            if (chk == BST_CHECKED) props->states |= STATE_SYSTEM_CHECKED;
            else props->states &= ~STATE_SYSTEM_CHECKED;
        } else if (style == BS_GROUPBOX) {
            props->role = ROLE_SYSTEM_GROUPING;
        } else if (style == BS_SPLITBUTTON || style == BS_DEFSPLITBUTTON) {
            props->role = ROLE_SYSTEM_SPLITBUTTON;
        } else {
            props->role = ROLE_SYSTEM_PUSHBUTTON;
        }
        props->states |= STATE_SYSTEM_FOCUSABLE;
        return TRUE;
    }
    if (_wcsicmp(cls, L"msctls_trackbar32") == 0 && idChild == CHILDID_SELF) {
        DWORD_PTR pos = 0;
        SendMessageTimeoutW(hwnd, TBM_GETPOS, 0, 0, SMTO_ABORTIFHUNG, 150, &pos);
        swprintf(props->value, 1024, L"%ld", (long)pos);
        props->haveVal = TRUE;
        props->role = ROLE_SYSTEM_SLIDER;
        props->states |= STATE_SYSTEM_FOCUSABLE;
        return TRUE;
    }
    if (_wcsicmp(cls, L"msctls_progress32") == 0 && idChild == CHILDID_SELF) {
        DWORD_PTR pos = 0, rmin = 0, rmax = 100;
        SendMessageTimeoutW(hwnd, PBM_GETPOS, 0, 0, SMTO_ABORTIFHUNG, 150, &pos);
        SendMessageTimeoutW(hwnd, PBM_GETRANGE, TRUE, 0, SMTO_ABORTIFHUNG, 150, &rmin);
        SendMessageTimeoutW(hwnd, PBM_GETRANGE, FALSE, 0, SMTO_ABORTIFHUNG, 150, &rmax);
        long span = (long)rmax - (long)rmin;
        long pct = (span > 0) ? (((long)pos - (long)rmin) * 100 / span) : (long)pos;
        swprintf(props->value, 1024, L"%ld%%", pct);
        props->haveVal = TRUE;
        props->role = ROLE_SYSTEM_PROGRESSBAR;
        return TRUE;
    }
    if (_wcsicmp(cls, L"msctls_updown32") == 0 && idChild == CHILDID_SELF) {
        DWORD_PTR pos = 0;
        SendMessageTimeoutW(hwnd, UDM_GETPOS32, 0, 0, SMTO_ABORTIFHUNG, 150, &pos);
        swprintf(props->value, 1024, L"%ld", (long)pos);
        props->haveVal = TRUE;
        props->role = ROLE_SYSTEM_SPINBUTTON;
        props->states |= STATE_SYSTEM_FOCUSABLE;
        return TRUE;
    }
    if (_wcsicmp(cls, L"msctls_statusbar32") == 0 && idChild == CHILDID_SELF) {
        props->role = ROLE_SYSTEM_STATUSBAR;
        DWORD_PTR parts = 0;
        SendMessageTimeoutW(hwnd, SB_GETPARTS, 0, 0, SMTO_ABORTIFHUNG, 150, &parts);
        int nparts = (int)(parts > 16 ? 16 : parts);
        if (nparts <= 0) nparts = 1;
        RemoteMem *rm = rmem_get(pid);
        if (rm) {
            props->value[0] = L'\0';
            for (int i = 0; i < nparts; i++) {
                wchar_t zero = L'\0';
                WriteProcessMemory(rm->hProc, rm->remoteBuf, &zero, sizeof(wchar_t), NULL);
                DWORD_PTR res = 0;
                SendMessageTimeoutW(hwnd, SB_GETTEXTW, (WPARAM)i, (LPARAM)rm->remoteBuf,
                                    SMTO_ABORTIFHUNG, 150, &res);
                wchar_t part[256] = L"";
                ReadProcessMemory(rm->hProc, rm->remoteBuf, part, sizeof(part) - sizeof(wchar_t), NULL);
                part[255] = L'\0';
                if (part[0]) {
                    if (props->value[0]) append_wbuf(props->value, 1024, L" | ");
                    append_wbuf(props->value, 1024, part);
                }
            }
            if (props->value[0]) props->haveVal = TRUE;
        }
        return TRUE;
    }
    if (_wcsicmp(cls, L"SysLink") == 0 && idChild == CHILDID_SELF) {
        props->role = ROLE_SYSTEM_LINK;
        props->states |= STATE_SYSTEM_FOCUSABLE;
        return TRUE;
    }
    if (_wcsicmp(cls, L"SysDateTimePick32") == 0 && idChild == CHILDID_SELF) {
        props->role = ROLE_SYSTEM_COMBOBOX;
        props->states |= STATE_SYSTEM_FOCUSABLE;
        RemoteMem *rm = rmem_get(pid);
        if (rm) {
            SYSTEMTIME st;
            memset(&st, 0, sizeof(st));
            WriteProcessMemory(rm->hProc, rm->remoteBuf, &st, sizeof(st), NULL);
            DWORD_PTR res = 0;
            SendMessageTimeoutW(hwnd, DTM_GETSYSTEMTIME, 0, (LPARAM)rm->remoteBuf,
                                SMTO_ABORTIFHUNG, 150, &res);
            if (res == GDT_VALID && ReadProcessMemory(rm->hProc, rm->remoteBuf, &st, sizeof(st), NULL)) {
                swprintf(props->value, 1024, L"%04u-%02u-%02u %02u:%02u:%02u",
                         st.wYear, st.wMonth, st.wDay, st.wHour, st.wMinute, st.wSecond);
                props->haveVal = TRUE;
            }
        }
        return TRUE;
    }
    if (_wcsicmp(cls, L"SysMonthCal32") == 0 && idChild == CHILDID_SELF) {
        props->uiaType = 50001; /* UIA_CalendarControlTypeId */
        props->states |= STATE_SYSTEM_FOCUSABLE;
        RemoteMem *rm = rmem_get(pid);
        if (rm) {
            SYSTEMTIME st;
            memset(&st, 0, sizeof(st));
            WriteProcessMemory(rm->hProc, rm->remoteBuf, &st, sizeof(st), NULL);
            DWORD_PTR res = 0;
            if (SendMessageTimeoutW(hwnd, MCM_GETCURSEL, 0, (LPARAM)rm->remoteBuf,
                                    SMTO_ABORTIFHUNG, 150, &res) && res) {
                if (ReadProcessMemory(rm->hProc, rm->remoteBuf, &st, sizeof(st), NULL)) {
                    swprintf(props->value, 1024, L"%04u-%02u-%02u", st.wYear, st.wMonth, st.wDay);
                    props->haveVal = TRUE;
                }
            }
        }
        return TRUE;
    }
    if (_wcsicmp(cls, L"SysIPAddress32") == 0 && idChild == CHILDID_SELF) {
        props->role = ROLE_SYSTEM_TEXT;
        props->states |= STATE_SYSTEM_FOCUSABLE;
        RemoteMem *rm = rmem_get(pid);
        if (rm) {
            DWORD addr = 0;
            WriteProcessMemory(rm->hProc, rm->remoteBuf, &addr, sizeof(addr), NULL);
            DWORD_PTR res = 0;
            SendMessageTimeoutW(hwnd, IPM_GETADDRESS, 0, (LPARAM)rm->remoteBuf,
                                SMTO_ABORTIFHUNG, 150, &res);
            if (ReadProcessMemory(rm->hProc, rm->remoteBuf, &addr, sizeof(addr), NULL)) {
                swprintf(props->value, 1024, L"%u.%u.%u.%u",
                         (addr >> 24) & 0xFF, (addr >> 16) & 0xFF,
                         (addr >> 8) & 0xFF, addr & 0xFF);
                props->haveVal = TRUE;
            }
        }
        return TRUE;
    }
    if (_wcsicmp(cls, L"msctls_hotkey32") == 0 && idChild == CHILDID_SELF) {
        props->role = ROLE_SYSTEM_TEXT;
        props->states |= STATE_SYSTEM_FOCUSABLE;
        DWORD_PTR hk = 0;
        SendMessageTimeoutW(hwnd, HKM_GETHOTKEY, 0, 0, SMTO_ABORTIFHUNG, 150, &hk);
        BYTE vk = LOBYTE(LOWORD(hk));
        BYTE mods = HIBYTE(LOWORD(hk));
        props->value[0] = L'\0';
        if (mods & HOTKEYF_CONTROL) append_wbuf(props->value, 1024, L"Ctrl+");
        if (mods & HOTKEYF_SHIFT) append_wbuf(props->value, 1024, L"Shift+");
        if (mods & HOTKEYF_ALT) append_wbuf(props->value, 1024, L"Alt+");
        if (vk) {
            wchar_t kbuf[32];
            swprintf(kbuf, 32, L"0x%02X", vk);
            append_wbuf(props->value, 1024, kbuf);
        } else {
            wcscpy(props->value, L"None");
        }
        props->haveVal = TRUE;
        return TRUE;
    }
    if (_wcsicmp(cls, L"ScrollBar") == 0 && idChild == CHILDID_SELF) {
        props->role = ROLE_SYSTEM_SCROLLBAR;
        DWORD_PTR pos = 0;
        SendMessageTimeoutW(hwnd, SBM_GETPOS, 0, 0, SMTO_ABORTIFHUNG, 150, &pos);
        swprintf(props->value, 1024, L"%ld", (long)pos);
        props->haveVal = TRUE;
        return TRUE;
    }
    if (_wcsicmp(cls, L"tooltips_class32") == 0 && idChild == CHILDID_SELF) {
        props->role = ROLE_SYSTEM_TOOLTIP;
        return TRUE;
    }
    if (_wcsicmp(cls, L"ComboBoxEx32") == 0 && idChild == CHILDID_SELF) {
        props->role = ROLE_SYSTEM_COMBOBOX;
        props->states |= STATE_SYSTEM_FOCUSABLE;
        return TRUE;
    }
    if (_wcsicmp(cls, L"SysAnimate32") == 0 && idChild == CHILDID_SELF) {
        props->role = 0x36; /* ROLE_SYSTEM_ANIMATION */
        return TRUE;
    }
    if (_wcsicmp(cls, L"msctls_netaddress") == 0 && idChild == CHILDID_SELF) {
        props->role = ROLE_SYSTEM_TEXT;
        props->states |= STATE_SYSTEM_FOCUSABLE;
        return TRUE;
    }
    return FALSE;
}

BOOL enum_win32_control_children(HWND hwnd, const wchar_t *cls,
                                 char **buf, size_t *cap, size_t *len,
                                 int *first) {
    if (_wcsicmp(cls, L"SysListView32") == 0) {
        DWORD_PTR cnt = 0;
        SendMessageTimeoutW(hwnd, LVM_GETITEMCOUNT, 0, 0, SMTO_ABORTIFHUNG, 150, &cnt);
        int n = (int)(cnt > 200 ? 200 : cnt);
        for (int i = 0; i < n; i++) {
            if (!*first) append_str(buf, cap, len, ",");
            *first = 0;
            serialize_node(hwnd, OBJID_CLIENT, i + 1, buf, cap, len);
        }
        return TRUE;
    }
    if (_wcsicmp(cls, L"ListBox") == 0 || _wcsicmp(cls, L"ComboLBox") == 0) {
        DWORD_PTR cnt = 0;
        SendMessageTimeoutW(hwnd, LB_GETCOUNT, 0, 0, SMTO_ABORTIFHUNG, 150, &cnt);
        int n = (int)(cnt > 200 ? 200 : cnt);
        for (int i = 0; i < n; i++) {
            if (!*first) append_str(buf, cap, len, ",");
            *first = 0;
            serialize_node(hwnd, OBJID_CLIENT, i + 1, buf, cap, len);
        }
        return TRUE;
    }
    if (_wcsicmp(cls, L"SysTabControl32") == 0) {
        DWORD_PTR cnt = 0;
        SendMessageTimeoutW(hwnd, TCM_GETITEMCOUNT, 0, 0, SMTO_ABORTIFHUNG, 150, &cnt);
        int n = (int)(cnt > 200 ? 200 : cnt);
        for (int i = 0; i < n; i++) {
            if (!*first) append_str(buf, cap, len, ",");
            *first = 0;
            serialize_node(hwnd, OBJID_CLIENT, i + 1, buf, cap, len);
        }
        return TRUE;
    }
    if (_wcsicmp(cls, L"ToolbarWindow32") == 0) {
        DWORD_PTR cnt = 0;
        SendMessageTimeoutW(hwnd, TB_BUTTONCOUNT, 0, 0, SMTO_ABORTIFHUNG, 150, &cnt);
        int n = (int)(cnt > 200 ? 200 : cnt);
        for (int i = 0; i < n; i++) {
            if (!*first) append_str(buf, cap, len, ",");
            *first = 0;
            serialize_node(hwnd, OBJID_CLIENT, i + 1, buf, cap, len);
        }
        return TRUE;
    }
    if (_wcsicmp(cls, L"SysHeader32") == 0) {
        DWORD_PTR cnt = 0;
        SendMessageTimeoutW(hwnd, HDM_GETITEMCOUNT, 0, 0, SMTO_ABORTIFHUNG, 150, &cnt);
        int n = (int)(cnt > 200 ? 200 : cnt);
        for (int i = 0; i < n; i++) {
            if (!*first) append_str(buf, cap, len, ",");
            *first = 0;
            serialize_node(hwnd, OBJID_CLIENT, i + 1, buf, cap, len);
        }
        return TRUE;
    }
    if (_wcsicmp(cls, L"SysTreeView32") == 0) {
        DWORD_PTR cur = 0;
        SendMessageTimeoutW(hwnd, TVM_GETNEXTITEM, TVGN_ROOT, 0, SMTO_ABORTIFHUNG, 150, &cur);
        int limit = 200;
        while (cur && limit-- > 0) {
            if (!*first) append_str(buf, cap, len, ",");
            *first = 0;
            serialize_node_full(hwnd, OBJID_CLIENT, (LONG)cur, (ULONG_PTR)cur, NULL, buf, cap, len, NULL);
            DWORD_PTR nxt = 0;
            SendMessageTimeoutW(hwnd, TVM_GETNEXTITEM, TVGN_NEXTVISIBLE, (LPARAM)cur, SMTO_ABORTIFHUNG, 100, &nxt);
            cur = nxt;
        }
        return TRUE;
    }
    return FALSE;
}

BOOL do_win32_control_action(HWND hwnd, const wchar_t *cls,
                             LONG idChild, ULONG_PTR itemHandle) {
    if (_wcsicmp(cls, L"SysTabControl32") == 0 && idChild > 0) {
        SendMessageTimeoutW(hwnd, TCM_SETCURSEL, (WPARAM)(idChild - 1), 0, SMTO_ABORTIFHUNG, 150, NULL);
        return TRUE;
    }
    if ((_wcsicmp(cls, L"ListBox") == 0 || _wcsicmp(cls, L"ComboLBox") == 0) && idChild > 0) {
        SendMessageTimeoutW(hwnd, LB_SETCURSEL, (WPARAM)(idChild - 1), 0, SMTO_ABORTIFHUNG, 150, NULL);
        return TRUE;
    }
    if (_wcsicmp(cls, L"SysTreeView32") == 0 && (itemHandle || idChild > 0)) {
        HTREEITEM hItem = itemHandle ? (HTREEITEM)itemHandle : (HTREEITEM)(ULONG_PTR)idChild;
        SendMessageTimeoutW(hwnd, TVM_EXPAND, TVE_TOGGLE, (LPARAM)hItem, SMTO_ABORTIFHUNG, 150, NULL);
        return TRUE;
    }
    if (_wcsicmp(cls, L"ComboBox") == 0) {
        DWORD_PTR dropped = 0;
        SendMessageTimeoutW(hwnd, CB_GETDROPPEDSTATE, 0, 0, SMTO_ABORTIFHUNG, 100, &dropped);
        PostMessageW(hwnd, CB_SHOWDROPDOWN, dropped ? FALSE : TRUE, 0);
        return TRUE;
    }
    if (_wcsicmp(cls, L"ToolbarWindow32") == 0 && idChild > 0) {
        DWORD pid = 0;
        GetWindowThreadProcessId(hwnd, &pid);
        RemoteMem *rm = rmem_get(pid);
        if (rm) {
            DWORD_PTR res = 0;
            if (SendMessageTimeoutW(hwnd, TB_GETBUTTON, (WPARAM)(idChild - 1), (LPARAM)rm->remoteBuf,
                                    SMTO_ABORTIFHUNG, 150, &res) && res) {
                int idCmd = 0;
                if (rm->isWow64) {
                    TBBUTTON_32 tb;
                    if (ReadProcessMemory(rm->hProc, rm->remoteBuf, &tb, sizeof(tb), NULL)) idCmd = tb.idCommand;
                } else {
                    TBBUTTON tb;
                    if (ReadProcessMemory(rm->hProc, rm->remoteBuf, &tb, sizeof(tb), NULL)) idCmd = tb.idCommand;
                }
                if (idCmd > 0) {
                    HWND parent = GetParent(hwnd);
                    PostMessageW(parent ? parent : hwnd, WM_COMMAND, MAKEWPARAM(idCmd, 0), (LPARAM)hwnd);
                    return TRUE;
                }
            }
        }
    }
    return FALSE;
}

BOOL set_win32_control_value(HWND hwnd, const wchar_t *cls, const wchar_t *val) {
    if (!val) return FALSE;
    if (_wcsicmp(cls, L"Edit") == 0 || _wcsicmp(cls, L"RichEdit20W") == 0 ||
        _wcsicmp(cls, L"RichEdit20A") == 0 || _wcsicmp(cls, L"RICHEDIT50W") == 0 ||
        _wcsicmp(cls, L"RICHEDIT50A") == 0 || _wcsicmp(cls, L"RichEdit60W") == 0) {
        DWORD_PTR res = 0;
        SendMessageTimeoutW(hwnd, WM_SETTEXT, 0, (LPARAM)val, SMTO_ABORTIFHUNG, 200, &res);
        return (res != 0);
    }
    if (_wcsicmp(cls, L"msctls_trackbar32") == 0) {
        long v = wcstol(val, NULL, 10);
        PostMessageW(hwnd, TBM_SETPOS, TRUE, (LPARAM)v);
        return TRUE;
    }
    if (_wcsicmp(cls, L"msctls_updown32") == 0) {
        long v = wcstol(val, NULL, 10);
        PostMessageW(hwnd, UDM_SETPOS32, 0, (LPARAM)v);
        return TRUE;
    }
    return FALSE;
}
