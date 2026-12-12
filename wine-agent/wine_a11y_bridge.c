/*
 * wine_a11y_bridge.c — Core Win32 accessibility bridge agent running inside Wine.
 *
 * Built twice: as the 64-bit wine-a11y-bridge.exe and as the 32-bit
 * wine-a11y-bridge32.exe. Both run side by side in one Wine prefix — a
 * 64-bit process can neither load a 32-bit hook DLL nor reliably read a
 * 32-bit window's controls through MSAA/UIA under Wine, so each agent
 * serves only the processes of its own bitness (IsWow64Process decides).
 * On a 32-bit-only Wine the 32-bit agent takes everything.
 *
 * Hooks SetWinEventHook(WINEVENT_OUTOFCONTEXT), coordinates MSAA/UIA
 * (bridge_uia_msaa.c), Win32/CommCtrl controls (bridge_controls.c), and
 * NVDA Controller ncalrpc (bridge_nvda_rpc.c), serving newline-delimited JSON
 * over stdio pipes to wine-a11y-sock — the one and only transport, the v0.9
 * mechanism that works on every Wine and Proton: the LINUX supervisor spawns
 * this exe with pipe stdin/stdout, so no Windows process ever touches the
 * AF_UNIX socket (the socket stays Linux-side only, between the supervisor
 * and the Orca extension).
 *
 * It also carries the BlindGameTalk stand-in behaviour programs probe for:
 * a hidden top-level "NVDA" window (class "wxWindowClassNR"), the system
 * screen-reader flag, and the per-bitness in-process hooks (wine-a11y-hook.dll
 * here, wine-a11y-hook32.dll in the 32-bit build).
 */

#include <winsock2.h>
#include <ws2tcpip.h>
#include "bridge.h"
#include <winsvc.h>
#include <tlhelp32.h>
#include <stdarg.h>

static HookRingBuffer *g_ring = NULL;
static HANDLE g_ring_map = NULL;
CtrlRingBuffer *g_ctrl_ring = NULL;
static HANDLE g_ctrl_ring_map = NULL;

static HANDLE g_stdin_handle = INVALID_HANDLE_VALUE;
static HANDLE g_stdout_handle = INVALID_HANDLE_VALUE;
/* --- Service-mode state ---------------------------------------------------
 *
 * --service: this process was started by the prefix's own services.exe (it
 * is registered as a real Windows service, rpc-bridge style). It is ONLY a
 * beacon: it announces the bridge's presence by writing a small flag file
 * inside the prefix — that flag IS the service's message and the Linux
 * supervisor's event-driven spawn trigger — it runs the prefix-idle watcher
 * so the prefix can close when the game is gone, and it deletes the flag on
 * the way out. It never spawns agents and never touches sockets: the agents
 * are spawned by the LINUX supervisor as stdio pipe children (the v0.9
 * transport), so the AF_UNIX socket stays Linux-side only. --sock <path> is
 * recorded for the flag content and diagnostics. */
static char g_sock_path[1080] = "";      /* Linux AF_UNIX path the supervisor binds */
static int g_service_mode = 0;           /* started by services.exe */
static int g_install_requested = 0;      /* --service-install: register and exit */
static int g_remove_requested = 0;       /* --service-remove: stop and delete */
static volatile LONG g_service_stop = 0; /* SCM stop / prefix-idle shutdown */
static SERVICE_STATUS_HANDLE g_svc_handle = 0;
static SERVICE_STATUS g_svc_status;
static HANDLE g_svc_stop_event = NULL;   /* named event the service signals */
/* Service-layer entry points, defined near the end of this file. */
static DWORD WINAPI idle_watch_thread_proc(LPVOID arg);

static HANDLE g_inst_mutex = NULL;       /* single-instance mutex (stdio mode) */
static HMODULE g_hook_dll_mod = NULL;    /* wine-a11y-hook[32].dll of this bitness */
static HHOOK g_menu_hook = NULL;
static HHOOK g_getmsg_hook = NULL;
static HWINEVENTHOOK g_event_hook = NULL;
static HANDLE g_io_thread = NULL;
static CRITICAL_SECTION g_io_lock;
IUIAutomation *g_uia = NULL;
static volatile LONG g_running = 1;
static DWORD g_main_tid = 0;
HWND g_msg_wnd = NULL;
static HWND g_last_focus_hwnd = NULL;
static HWND g_last_fg_hwnd = NULL;
static ReportedNode g_last_reported;
static UINT g_nav_vk = 0;    /* last navigation key the hook saw, for caret reads */
static UINT g_nav_polls = 0; /* polls spent waiting for the app to move the caret */
static HWND g_fake_nvda_wnd = NULL;

/* --- Bitness ownership ----------------------------------------------------
 *
 * The 64-bit agent answers only for 64-bit processes, the 32-bit agent only
 * for WoW64 ones; on a 32-bit-only Wine (no syswow64) the 32-bit agent is
 * the only one running and owns every window. Ownership is decided per
 * window via the owning process, never per window rect or z-order. */

#ifndef _WIN64
static BOOL g_handles_all = FALSE; /* pure 32-bit Wine: no 64-bit agent exists */
#else
#define g_handles_all 0 /* a 64-bit agent always shares the prefix with the 32-bit one */
#endif

static BOOL pid_matches_bitness(DWORD pid) {
    if (pid == 0 || pid == GetCurrentProcessId()) return TRUE;
    if (g_handles_all) return TRUE;
    HANDLE h = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, FALSE, pid);
    if (!h) return TRUE; /* cannot tell — better to answer than to go silent */
    BOOL wow = FALSE;
    IsWow64Process(h, &wow);
    CloseHandle(h);
#ifdef _WIN64
    return !wow;
#else
    return wow;
#endif
}

static BOOL hwnd_matches_bitness(HWND hwnd) {
    DWORD pid = 0;
    GetWindowThreadProcessId(hwnd, &pid);
    return pid_matches_bitness(pid);
}

/* --- JSON string escaping & safe buffer helpers --- */

BOOL append_str(char **buf, size_t *cap, size_t *len, const char *s) {
    if (!s) return TRUE;
    size_t slen = strlen(s);
    if (*len + slen + 1 > *cap) {
        size_t new_cap = (*cap == 0) ? 1024 : *cap * 2;
        while (new_cap < *len + slen + 1) {
            if (new_cap > ((size_t)-1) / 2) return FALSE;
            new_cap *= 2;
        }
        char *nb = (char *)realloc(*buf, new_cap);
        if (!nb) return FALSE;
        *buf = nb;
        *cap = new_cap;
    }
    memcpy(*buf + *len, s, slen);
    *len += slen;
    (*buf)[*len] = '\0';
    return TRUE;
}

void append_json_wstr(char **buf, size_t *cap, size_t *len, const wchar_t *ws) {
    if (!ws) {
        append_str(buf, cap, len, "null");
        return;
    }
    int u8len = WideCharToMultiByte(CP_UTF8, 0, ws, -1, NULL, 0, NULL, NULL);
    if (u8len <= 0) {
        append_str(buf, cap, len, "\"\"");
        return;
    }
    char *u8 = (char *)malloc((size_t)u8len);
    if (!u8) {
        append_str(buf, cap, len, "\"\"");
        return;
    }
    WideCharToMultiByte(CP_UTF8, 0, ws, -1, u8, u8len, NULL, NULL);

    append_str(buf, cap, len, "\"");
    for (int i = 0; u8[i] != '\0'; i++) {
        unsigned char c = (unsigned char)u8[i];
        char esc[8];
        if (c == '"') append_str(buf, cap, len, "\\\"");
        else if (c == '\\') append_str(buf, cap, len, "\\\\");
        else if (c == '\n') append_str(buf, cap, len, "\\n");
        else if (c == '\r') append_str(buf, cap, len, "\\r");
        else if (c == '\t') append_str(buf, cap, len, "\\t");
        else if (c < 0x20) {
            snprintf(esc, sizeof(esc), "\\u%04x", c);
            append_str(buf, cap, len, esc);
        } else {
            esc[0] = (char)c;
            esc[1] = '\0';
            append_str(buf, cap, len, esc);
        }
    }
    append_str(buf, cap, len, "\"");
    free(u8);
}

void append_wbuf(wchar_t *dst, size_t dstChars, const wchar_t *src) {
    size_t cur = wcslen(dst);
    size_t slen = wcslen(src);
    if (cur + slen + 1 >= dstChars) {
        if (cur + 1 >= dstChars) return;
        slen = dstChars - cur - 1;
    }
    wmemcpy(dst + cur, src, slen);
    dst[cur + slen] = L'\0';
}

static void send_line(const char *line) {
    if (!line) return;
    EnterCriticalSection(&g_io_lock);
    if (g_stdout_handle != INVALID_HANDLE_VALUE) {
        size_t total = strlen(line);
        size_t sent = 0;
        while (sent < total) {
            DWORD written = 0;
            if (!WriteFile(g_stdout_handle, line + sent, (DWORD)(total - sent), &written, NULL) || written == 0) {
                g_running = 0;
                break;
            }
            sent += (size_t)written;
        }
        if (g_running) {
            DWORD written = 0;
            WriteFile(g_stdout_handle, "\n", 1, &written, NULL);
        }
    }
    LeaveCriticalSection(&g_io_lock);
}

/* --- Node serialization --- */

void serialize_node_full(HWND hwnd, LONG idObject, LONG idChild,
                         ULONG_PTR itemHandle, IAccessible *ev_ia,
                         char **buf, size_t *cap, size_t *len,
                         ReportedNode *outInfo) {
    if (!hwnd || !IsWindow(hwnd)) {
        append_str(buf, cap, len, "null");
        return;
    }

    wchar_t cls[128] = L"";
    GetClassNameW(hwnd, cls, 128);

    wchar_t wtext[512] = L"";
    if (idChild == CHILDID_SELF && itemHandle == 0) {
        GetWindowTextW(hwnd, wtext, 512);
        if (_wcsicmp(cls, L"Static") == 0) {
            LONG st = GetWindowLongW(hwnd, GWL_STYLE) & SS_TYPEMASK;
            if (st == SS_ICON || st == SS_BITMAP || wtext[0] == 0xFFFF) {
                wtext[0] = L'\0';
            }
        }
    }

    DWORD pid = 0;
    GetWindowThreadProcessId(hwnd, &pid);

    RECT rc = {0, 0, 0, 0};
    GetWindowRect(hwnd, &rc);

    BSTR accName = NULL;
    BSTR accVal = NULL;
    BSTR accDesc = NULL;
    LONG accChildren = 0;

    ControlProps props;
    memset(&props, 0, sizeof(props));

    IAccessible *ia = ev_ia;
    BOOL release_ia = FALSE;
    if (!ia) {
        HRESULT hrIa = AccessibleObjectFromWindow(
            hwnd, (DWORD)(idObject != 0 ? idObject : OBJID_CLIENT),
            &IID_IAccessible, (void **)&ia);
        if (SUCCEEDED(hrIa) && ia) {
            release_ia = TRUE;
        } else {
            ia = NULL;
        }
    }

    VARIANT varChild;
    VariantInit(&varChild);
    if (ia) {
        varChild.vt = VT_I4;
        varChild.lVal = idChild;
        IAccessible_get_accName(ia, varChild, &accName);
        IAccessible_get_accValue(ia, varChild, &accVal);
        IAccessible_get_accDescription(ia, varChild, &accDesc);
        VARIANT vRole, vState;
        VariantInit(&vRole);
        VariantInit(&vState);
        if (SUCCEEDED(IAccessible_get_accRole(ia, varChild, &vRole)) && vRole.vt == VT_I4) {
            props.role = vRole.lVal;
        }
        if (SUCCEEDED(IAccessible_get_accState(ia, varChild, &vState)) && vState.vt == VT_I4) {
            props.states = vState.lVal;
        }
        if (idChild == CHILDID_SELF) {
            IAccessible_get_accChildCount(ia, &accChildren);
        }
        query_msaa_extra(ia, idChild, &props);
        VariantClear(&vRole);
        VariantClear(&vState);
        if (release_ia) IAccessible_Release(ia);
    }

    /* Direct Win32 / CommCtrl enrichment */
    inspect_win32_control(hwnd, cls, pid, idChild, itemHandle, &props);

    /* UIA enrichment for modern / custom controls or missing metadata */
    BSTR uiaName = NULL;
    BSTR uiaVal = NULL;
    if (g_uia && (!props.haveName && ((!accName && !wtext[0]) ||
        props.role == 0 || props.role == ROLE_SYSTEM_CLIENT || idChild > 0))) {
        enrich_uia_control(hwnd, idChild, &props, &uiaName, &uiaVal);
    }

    wchar_t *editText = NULL;
    DWORD selStart = 0, selEnd = 0;
    if (idChild == CHILDID_SELF &&
        (_wcsicmp(cls, L"Edit") == 0 || _wcsicmp(cls, L"RichEdit20W") == 0 ||
         _wcsicmp(cls, L"RichEdit20A") == 0 || _wcsicmp(cls, L"RICHEDIT50W") == 0 ||
         _wcsicmp(cls, L"RICHEDIT50A") == 0 || _wcsicmp(cls, L"RichEdit60W") == 0)) {
        editText = read_edit_text(hwnd, &selStart, &selEnd);
    }

    const wchar_t *bestName = props.haveName ? props.name
                            : (accName ? accName : (uiaName ? uiaName : (wtext[0] ? wtext : NULL)));
    const wchar_t *bestVal = editText ? editText
                           : (props.haveVal ? props.value : (accVal ? accVal : uiaVal));

    wchar_t dlgDesc[512] = L"";
    if (!accDesc && idChild == CHILDID_SELF && _wcsicmp(cls, L"#32770") == 0) {
        HWND ch = GetWindow(hwnd, GW_CHILD);
        while (ch) {
            if (IsWindowVisible(ch)) {
                wchar_t ccls[64] = L"";
                GetClassNameW(ch, ccls, 64);
                if (_wcsicmp(ccls, L"Static") == 0) {
                    LONG sst = GetWindowLongW(ch, GWL_STYLE) & SS_TYPEMASK;
                    if (sst != SS_ICON && sst != SS_BITMAP) {
                        wchar_t stxt[256] = L"";
                        GetWindowTextW(ch, stxt, 256);
                        if (stxt[0] && stxt[0] != 0xFFFF) {
                            if (dlgDesc[0]) append_wbuf(dlgDesc, 512, L" ");
                            append_wbuf(dlgDesc, 512, stxt);
                        }
                    }
                }
            }
            ch = GetWindow(ch, GW_HWNDNEXT);
        }
    }
    const wchar_t *bestDesc = accDesc ? accDesc : (dlgDesc[0] ? dlgDesc : NULL);

    int directChildren = 0;
    if (idChild == CHILDID_SELF && itemHandle == 0) {
        HWND ch = GetWindow(hwnd, GW_CHILD);
        while (ch) {
            directChildren++;
            ch = GetWindow(ch, GW_HWNDNEXT);
        }
    }

    RECT bestRect = props.haveRect ? props.itemRect : rc;

    if (outInfo) {
        outInfo->hwnd = hwnd;
        outInfo->idChild = idChild;
        outInfo->itemHandle = itemHandle;
        outInfo->role = props.role;
        outInfo->states = props.states;
        outInfo->selStart = selStart;
        outInfo->selEnd = selEnd;
        if (bestName) wcsncpy(outInfo->name, bestName, 511);
        else outInfo->name[0] = L'\0';
        outInfo->name[511] = L'\0';
        if (bestVal) wcsncpy(outInfo->value, bestVal, 511);
        else outInfo->value[0] = L'\0';
        outInfo->value[511] = L'\0';
    }

    char tmp[320];
    snprintf(tmp, sizeof(tmp),
             "{\"hwnd\":\"0x%llx\",\"pid\":%lu,\"idChild\":%ld,\"itemHandle\":\"0x%llx\",\"className\":",
             (unsigned long long)(ULONG_PTR)hwnd, pid, idChild, (unsigned long long)itemHandle);
    append_str(buf, cap, len, tmp);
    append_json_wstr(buf, cap, len, cls);

    append_str(buf, cap, len, ",\"name\":");
    append_json_wstr(buf, cap, len, bestName);

    append_str(buf, cap, len, ",\"value\":");
    append_json_wstr(buf, cap, len, bestVal);

    append_str(buf, cap, len, ",\"description\":");
    append_json_wstr(buf, cap, len, bestDesc);

    if (props.shortcut[0]) {
        append_str(buf, cap, len, ",\"shortcut\":");
        append_json_wstr(buf, cap, len, props.shortcut);
    }

    if (props.row > 0 || props.col > 0) {
        snprintf(tmp, sizeof(tmp),
                 ",\"table\":{\"row\":%d,\"col\":%d,\"rowSpan\":%d,\"colSpan\":%d}",
                 props.row, props.col, props.rowSpan > 0 ? props.rowSpan : 1,
                 props.colSpan > 0 ? props.colSpan : 1);
        append_str(buf, cap, len, tmp);
    }

    snprintf(tmp, sizeof(tmp),
             ",\"role\":%ld,\"states\":%ld,\"uiaControlType\":%d,"
             "\"pos\":[%d,%d,%d],"
             "\"caret\":[%lu,%lu],"
             "\"rect\":[%ld,%ld,%ld,%ld],\"childCount\":%d,\"accChildCount\":%ld}",
             props.role, props.states, props.uiaType,
             props.posIdx, props.posTotal, props.posLevel,
             selStart, selEnd,
             bestRect.left, bestRect.top, bestRect.right - bestRect.left, bestRect.bottom - bestRect.top,
             directChildren, accChildren);
    append_str(buf, cap, len, tmp);

    if (editText) free(editText);
    if (accName) SysFreeString(accName);
    if (accVal) SysFreeString(accVal);
    if (accDesc) SysFreeString(accDesc);
    if (uiaName) SysFreeString(uiaName);
    if (uiaVal) SysFreeString(uiaVal);
}

void serialize_node(HWND hwnd, LONG idObject, LONG idChild,
                    char **buf, size_t *cap, size_t *len) {
    serialize_node_full(hwnd, idObject, idChild, 0, NULL, buf, cap, len, NULL);
}

/* --- Resolve effective focused control + child item --- */

static void resolve_effective_focus(HWND *outHwnd, LONG *outChild, ULONG_PTR *outHtree) {
    *outHwnd = NULL;
    *outChild = CHILDID_SELF;
    *outHtree = 0;

    HWND fg = GetForegroundWindow();
    if (!fg || !IsWindow(fg)) fg = g_last_fg_hwnd;
    HWND target = NULL;
    if (fg && IsWindow(fg)) {
        wchar_t fg_cls[64] = L"";
        GetClassNameW(fg, fg_cls, 64);
        if (wcscmp(fg_cls, L"#32769") != 0) {
            DWORD tid = GetWindowThreadProcessId(fg, NULL);
            GUITHREADINFO gti;
            memset(&gti, 0, sizeof(gti));
            gti.cbSize = sizeof(gti);
            if (GetGUIThreadInfo(tid, &gti) && gti.hwndFocus) {
                target = gti.hwndFocus;
            } else {
                target = fg;
            }
        }
    }
    if ((!target || !IsWindow(target)) && g_last_focus_hwnd && IsWindow(g_last_focus_hwnd)) {
        target = g_last_focus_hwnd;
    }
    if (!target) target = fg;
    if (!target || !IsWindow(target)) return;

    *outHwnd = target;
    wchar_t cls[128] = L"";
    GetClassNameW(target, cls, 128);

    if (_wcsicmp(cls, L"SysListView32") == 0) {
        DWORD_PTR idx = (DWORD_PTR)-1;
        SendMessageTimeoutW(target, LVM_GETNEXTITEM, (WPARAM)-1, LVNI_FOCUSED, SMTO_ABORTIFHUNG, 100, &idx);
        if ((int)idx < 0) {
            SendMessageTimeoutW(target, LVM_GETNEXTITEM, (WPARAM)-1, LVNI_SELECTED, SMTO_ABORTIFHUNG, 100, &idx);
        }
        if ((int)idx >= 0) *outChild = (LONG)idx + 1;
    } else if (_wcsicmp(cls, L"ListBox") == 0 || _wcsicmp(cls, L"ComboLBox") == 0) {
        DWORD_PTR cur = (DWORD_PTR)-1;
        SendMessageTimeoutW(target, LB_GETCURSEL, 0, 0, SMTO_ABORTIFHUNG, 100, &cur);
        if ((int)cur >= 0) *outChild = (LONG)cur + 1;
    } else if (_wcsicmp(cls, L"SysTreeView32") == 0) {
        DWORD_PTR hItem = 0;
        SendMessageTimeoutW(target, TVM_GETNEXTITEM, TVGN_CARET, 0, SMTO_ABORTIFHUNG, 100, &hItem);
        if (hItem) {
            *outHtree = (ULONG_PTR)hItem;
            *outChild = (LONG)(ULONG_PTR)hItem;
        }
    } else if (_wcsicmp(cls, L"SysTabControl32") == 0) {
        DWORD_PTR cur = (DWORD_PTR)-1;
        SendMessageTimeoutW(target, TCM_GETCURSEL, 0, 0, SMTO_ABORTIFHUNG, 100, &cur);
        if ((int)cur >= 0) *outChild = (LONG)cur + 1;
    }
}

/* --- Menu & navigation hook receiver (from wine-a11y-hook.dll) --- */

static void emit_menu_item_focus(DWORD pid, UINT item, const wchar_t *name) {
    char *buf = NULL;
    size_t cap = 0, len = 0;
    char hdr[256];
    snprintf(hdr, sizeof(hdr),
             "{\"type\":\"event\",\"event\":\"focus\",\"node\":"
             "{\"hwnd\":\"0x%x\",\"pid\":%lu,\"idChild\":%u,\"itemHandle\":\"0x0\","
             "\"className\":\"#32768\",\"name\":",
             0x32768 + (item & 0xFFFF), pid, item + 1);
    append_str(&buf, &cap, &len, hdr);
    append_json_wstr(&buf, &cap, &len, name);
    append_str(&buf, &cap, &len,
               ",\"value\":null,\"description\":null,\"role\":12,\"states\":1048580,\"uiaControlType\":50010,"
               "\"pos\":[0,0,0],\"caret\":[0,0],\"rect\":[0,0,0,0],\"childCount\":0,\"accChildCount\":0}}");
    send_line(buf);
    free(buf);
}

/* Returns TRUE when the poll is done (an event was emitted, the change was
 * recorded, or the key is not one worth polling for); FALSE means the key was
 * seen but the application has not moved the caret/value yet — the caller
 * keeps polling. Wine delivers key messages and cross-process EM_GETSEL
 * answers with noticeable latency, and the first poll after a WM_KEYDOWN all
 * too often races the caret move, which would swallow exactly the
 * character-by-character reads the arrows exist for. */
static BOOL check_nav_focus_change(UINT nav_vk) {
    HWND fg = GetForegroundWindow();
    if (fg && IsWindow(fg)) {
        DWORD tid = GetWindowThreadProcessId(fg, NULL);
        GUITHREADINFO gti;
        memset(&gti, 0, sizeof(gti));
        gti.cbSize = sizeof(gti);
        if (GetGUIThreadInfo(tid, &gti) && (gti.flags & (GUI_INMENUMODE | GUI_POPUPMENUMODE))) {
            return TRUE; /* menus announce through the menu events */
        }
    }

    HWND target = NULL;
    LONG idChild = CHILDID_SELF;
    ULONG_PTR htree = 0;
    resolve_effective_focus(&target, &idChild, &htree);
    if (!target || !IsWindow(target)) return TRUE;
    /* The agent of the other bitness owns this window: its controls only
     * read correctly there, so leave the poll to it. */
    if (!hwnd_matches_bitness(target)) return TRUE;

    char *buf = NULL;
    size_t cap = 0, len = 0;
    ReportedNode cur;
    memset(&cur, 0, sizeof(cur));
    serialize_node_full(target, OBJID_CLIENT, idChild, htree, NULL, &buf, &cap, &len, &cur);

    /* Pure navigation keys (arrows, Home/End, PageUp/PageDown) never edit
     * text: whenever the selection moved, that movement IS the caret, even
     * when the last reported value is still stale from typing this poll
     * never saw. Reading the caret then must not lose that first move to a
     * valueChange blast of the whole field. Typing keys (Space/Tab/Enter)
     * stay silent here — the typed-character echo already spoke the space,
     * Enter must be silent, and Tab moving focus is announced by the focus
     * event; re-reading the whole field on top would be noise. */
    const BOOL pure_nav = (nav_vk == VK_LEFT || nav_vk == VK_RIGHT || nav_vk == VK_UP ||
                           nav_vk == VK_DOWN || nav_vk == VK_HOME || nav_vk == VK_END ||
                           nav_vk == VK_PRIOR || nav_vk == VK_NEXT);
    const BOOL typing_key = (nav_vk == VK_SPACE || nav_vk == VK_TAB || nav_vk == VK_RETURN);
    const BOOL sel_changed = (cur.selStart != g_last_reported.selStart ||
                              cur.selEnd != g_last_reported.selEnd);
    const BOOL focus_changed = (cur.hwnd != g_last_reported.hwnd ||
                                cur.idChild != g_last_reported.idChild ||
                                cur.itemHandle != g_last_reported.itemHandle);
    const BOOL state_changed = (cur.states != g_last_reported.states);
    const BOOL value_changed = (wcscmp(cur.value, g_last_reported.value) != 0);
    const BOOL name_changed = (wcscmp(cur.name, g_last_reported.name) != 0);

    const char *evName = NULL;
    if (pure_nav && sel_changed) {
        evName = "caret";
    } else if (focus_changed) {
        evName = "focus";
    } else if (state_changed) {
        evName = "stateChange";
    } else if (typing_key) {
        evName = NULL; /* typed-character echo covers it */
    } else if (value_changed) {
        evName = "valueChange";
    } else if (name_changed) {
        evName = "nameChange";
    } else if (sel_changed) {
        evName = "caret";
    }

    if (evName && buf) {
        char *out = NULL;
        size_t ocap = 0, olen = 0;
        char hdr[128];
        snprintf(hdr, sizeof(hdr), "{\"type\":\"event\",\"event\":\"%s\",\"node\":", evName);
        append_str(&out, &ocap, &olen, hdr);
        append_str(&out, &ocap, &olen, buf);
        append_str(&out, &ocap, &olen, "}");
        send_line(out);
        free(out);
    }
    if (evName || sel_changed || focus_changed || state_changed || value_changed || name_changed) {
        /* Bookkeeping catches up for silent changes too (typing, overwrite),
         * so the next caret poll compares against the fresh offsets. */
        g_last_reported = cur;
    } else if (pure_nav || typing_key) {
        /* Nothing moved yet: the key has not been processed. Keep polling. */
        if (buf) free(buf);
        return FALSE;
    }
    if (buf) free(buf);
    return TRUE;
}

static LRESULT CALLBACK bridge_wnd_proc(HWND hwnd, UINT msg, WPARAM wParam, LPARAM lParam) {
    if (msg == WM_HOOK_EVENT && g_ring) {
        MemoryBarrier();
        LONG idx = ((LONG)wParam) & (RING_SLOTS - 1);
        HookRingSlot slot = g_ring->slots[idx];
        slot.text[255] = L'\0';
        if (slot.kind == EVT_TYPED_CHAR) {
            wchar_t ws[2] = { slot.text[0], L'\0' };
            char *buf = NULL;
            size_t cap = 0, len = 0;
            char hdr[160];
            snprintf(hdr, sizeof(hdr),
                     "{\"type\":\"event\",\"event\":\"typedCharacter\",\"hwnd\":\"0x%llx\",\"pid\":%lu,\"ch\":",
                     (unsigned long long)slot.hwnd_val, slot.pid);
            append_str(&buf, &cap, &len, hdr);
            append_json_wstr(&buf, &cap, &len, ws);
            append_str(&buf, &cap, &len, "}");
            send_line(buf);
            free(buf);
        } else if (slot.kind == EVT_MENU_CLOSE) {
            /* Hook events may arrive through the other agent when this one
             * was down at hook-install time; only serialize the focus when
             * the window is actually ours to read. */
            if (!pid_matches_bitness(slot.pid)) return 0;
            HWND target = NULL;
            LONG idChild = CHILDID_SELF;
            ULONG_PTR htree = 0;
            resolve_effective_focus(&target, &idChild, &htree);
            if (target && IsWindow(target)) {
                char *buf = NULL;
                size_t cap = 0, len = 0;
                append_str(&buf, &cap, &len, "{\"type\":\"event\",\"event\":\"focus\",\"node\":");
                serialize_node_full(target, OBJID_CLIENT, idChild, htree, NULL,
                                    &buf, &cap, &len, &g_last_reported);
                append_str(&buf, &cap, &len, "}");
                send_line(buf);
                free(buf);
            }
        } else if (slot.kind == EVT_MENU_SELECT && slot.text[0]) {
            emit_menu_item_focus(slot.pid, slot.item, slot.text);
        } else if (slot.kind == EVT_NAV_HINT) {
            g_nav_vk = slot.item;
            g_nav_polls = 0;
            SetTimer(hwnd, TIMER_NAV_CHECK, 25, NULL);
        }
        return 0;
    }
    if (msg == WM_CTRL_EVENT && g_ctrl_ring) {
        MemoryBarrier();
        LONG idx = ((LONG)wParam) & (CTRL_RING_SLOTS - 1);
        CtrlRingSlot slot = g_ctrl_ring->slots[idx];
        slot.text[CTRL_TEXT_CHARS - 1] = L'\0';
        if (slot.kind == CTRL_SPEAK_TEXT && slot.text[0]) {
            char *buf = NULL;
            size_t cap = 0, len = 0;
            append_str(&buf, &cap, &len, "{\"type\":\"event\",\"event\":\"controllerSpeak\",\"text\":");
            append_json_wstr(&buf, &cap, &len, slot.text);
            append_str(&buf, &cap, &len, "}");
            send_line(buf);
            free(buf);
        } else if (slot.kind == CTRL_CANCEL_SPEECH) {
            send_line("{\"type\":\"event\",\"event\":\"controllerCancel\"}");
        } else if (slot.kind == CTRL_BRAILLE_MSG && slot.text[0]) {
            char *buf = NULL;
            size_t cap = 0, len = 0;
            append_str(&buf, &cap, &len, "{\"type\":\"event\",\"event\":\"controllerBraille\",\"text\":");
            append_json_wstr(&buf, &cap, &len, slot.text);
            append_str(&buf, &cap, &len, "}");
            send_line(buf);
            free(buf);
        }
        return 0;
    }
    if (msg == WM_TIMER && wParam == TIMER_NAV_CHECK) {
        BOOL done = check_nav_focus_change(g_nav_vk);
        g_nav_polls++;
        KillTimer(hwnd, TIMER_NAV_CHECK);
        if (!done && g_nav_polls < 8) {
            /* ~200ms total: give the game's message loop time to actually
             * move the caret before giving up on this key. */
            SetTimer(hwnd, TIMER_NAV_CHECK, 25, NULL);
        }
        return 0;
    }
    if (msg == WM_CLOSE) {
        PostQuitMessage(0);
        return 0;
    }
    return DefWindowProcW(hwnd, msg, wParam, lParam);
}

/* --- WinEvent hook --- */

static const char *event_name(DWORD ev) {
    switch (ev) {
        case EVENT_SYSTEM_FOREGROUND: return "foreground";
        case EVENT_OBJECT_FOCUS: return "focus";
        case EVENT_OBJECT_NAMECHANGE: return "nameChange";
        case EVENT_OBJECT_VALUECHANGE: return "valueChange";
        case EVENT_OBJECT_STATECHANGE: return "stateChange";
        case EVENT_OBJECT_SELECTION: return "selection";
        case EVENT_SYSTEM_MENUSTART: return "menuStart";
        case EVENT_SYSTEM_MENUEND: return "menuEnd";
        case EVENT_SYSTEM_MENUPOPUPSTART: return "menuStart";
        case EVENT_SYSTEM_MENUPOPUPEND: return "menuEnd";
        default: return NULL;
    }
}

static void CALLBACK win_event_proc(
    HWINEVENTHOOK hook, DWORD event, HWND hwnd,
    LONG idObject, LONG idChild, DWORD dwEventThread, DWORD dwmsEventTime
) {
    (void)hook; (void)dwEventThread; (void)dwmsEventTime;
    const char *ename = event_name(event);
    if (!ename || !hwnd || !IsWindow(hwnd)) return;
    /* The WinEvent hook delivers every process's events; anything owned by
     * a process of the other bitness belongs to the other agent. */
    if (!hwnd_matches_bitness(hwnd)) return;

    if (event == EVENT_OBJECT_FOCUS) g_last_focus_hwnd = hwnd;
    else if (event == EVENT_SYSTEM_FOREGROUND) g_last_fg_hwnd = hwnd;

    if (!g_running) return;

    IAccessible *ev_ia = NULL;
    VARIANT ev_child;
    VariantInit(&ev_child);
    LONG resolved_child = idChild;
    if (SUCCEEDED(AccessibleObjectFromEvent(hwnd, idObject, idChild, &ev_ia, &ev_child)) && ev_ia) {
        if (ev_child.vt == VT_I4) resolved_child = ev_child.lVal;
    } else {
        ev_ia = NULL;
    }

    ULONG_PTR htree = 0;
    if (event == EVENT_OBJECT_FOCUS || event == EVENT_OBJECT_SELECTION) {
        wchar_t cls[128] = L"";
        GetClassNameW(hwnd, cls, 128);
        if (_wcsicmp(cls, L"SysListView32") == 0 && resolved_child == CHILDID_SELF) {
            DWORD_PTR idx = (DWORD_PTR)-1;
            SendMessageTimeoutW(hwnd, LVM_GETNEXTITEM, (WPARAM)-1, LVNI_FOCUSED, SMTO_ABORTIFHUNG, 80, &idx);
            if ((int)idx < 0) SendMessageTimeoutW(hwnd, LVM_GETNEXTITEM, (WPARAM)-1, LVNI_SELECTED, SMTO_ABORTIFHUNG, 80, &idx);
            if ((int)idx >= 0) resolved_child = (LONG)idx + 1;
        } else if ((_wcsicmp(cls, L"ListBox") == 0 || _wcsicmp(cls, L"ComboLBox") == 0) && resolved_child == CHILDID_SELF) {
            DWORD_PTR cur = (DWORD_PTR)-1;
            SendMessageTimeoutW(hwnd, LB_GETCURSEL, 0, 0, SMTO_ABORTIFHUNG, 80, &cur);
            if ((int)cur >= 0) resolved_child = (LONG)cur + 1;
        } else if (_wcsicmp(cls, L"SysTabControl32") == 0 && resolved_child == CHILDID_SELF) {
            DWORD_PTR cur = (DWORD_PTR)-1;
            SendMessageTimeoutW(hwnd, TCM_GETCURSEL, 0, 0, SMTO_ABORTIFHUNG, 80, &cur);
            if ((int)cur >= 0) resolved_child = (LONG)cur + 1;
        } else if (_wcsicmp(cls, L"SysTreeView32") == 0) {
            DWORD_PTR hi = 0;
            SendMessageTimeoutW(hwnd, TVM_GETNEXTITEM, TVGN_CARET, 0, SMTO_ABORTIFHUNG, 80, &hi);
            if (hi) {
                htree = (ULONG_PTR)hi;
                resolved_child = (LONG)htree;
            }
        }
    }

    /* A state change that only moves the focus bit on or off is the focus
     * story being told twice: the EVENT_OBJECT_FOCUS that precedes (or
     * follows) it already announced that control, so reading it again — let
     * alone with "focused" appended — is the double announcement Orca never
     * makes. Swallow those here and let the focus event do the talking. */
    if (event == EVENT_OBJECT_STATECHANGE && ev_ia &&
        hwnd == g_last_reported.hwnd &&
        resolved_child == g_last_reported.idChild) {
        VARIANT vs;
        VariantInit(&vs);
        LONG st = -1;
        if (SUCCEEDED(IAccessible_get_accState(ev_ia, ev_child, &vs)) &&
            (vs.vt == VT_I4 || vs.vt == VT_UI4)) {
            st = vs.lVal;
        }
        VariantClear(&vs);
        if (st >= 0 && ((DWORD)st & ~STATE_SYSTEM_FOCUSED) ==
                       ((DWORD)g_last_reported.states & ~STATE_SYSTEM_FOCUSED)) {
            IAccessible_Release(ev_ia);
            VariantClear(&ev_child);
            return;
        }
    }

    char *buf = NULL;
    size_t cap = 0, len = 0;
    char hdr[160];
    snprintf(hdr, sizeof(hdr), "{\"type\":\"event\",\"event\":\"%s\",\"node\":", ename);
    append_str(&buf, &cap, &len, hdr);
    ReportedNode *rep = (event == EVENT_OBJECT_FOCUS || event == EVENT_OBJECT_SELECTION) ? &g_last_reported : NULL;
    serialize_node_full(
        hwnd, idObject == OBJID_WINDOW ? OBJID_CLIENT : idObject,
        resolved_child, htree, ev_ia, &buf, &cap, &len, rep);
    append_str(&buf, &cap, &len, "}");
    send_line(buf);
    free(buf);
    if (ev_ia) IAccessible_Release(ev_ia);
    VariantClear(&ev_child);
}

/* --- Command handling on main STA thread --- */

static HWND parse_hwnd(const char *s) {
    if (!s) return NULL;
    unsigned long long val = strtoull(s, NULL, 0);
    return (HWND)(ULONG_PTR)val;
}

static ULONG_PTR parse_uptr(const char *s) {
    if (!s) return 0;
    return (ULONG_PTR)strtoull(s, NULL, 0);
}

static const char *find_json_str(const char *json, const char *key, char *out, size_t out_sz) {
    char pat[64];
    snprintf(pat, sizeof(pat), "\"%s\":\"", key);
    const char *p = strstr(json, pat);
    if (!p) return NULL;
    p += strlen(pat);
    size_t i = 0;
    while (*p && *p != '"' && i + 1 < out_sz) {
        if (*p == '\\' && *(p + 1)) {
            p++;
        }
        out[i++] = *p++;
    }
    out[i] = '\0';
    return out;
}

static long find_json_int(const char *json, const char *key, long defval) {
    char pat[64];
    snprintf(pat, sizeof(pat), "\"%s\":", key);
    const char *p = strstr(json, pat);
    if (!p) return defval;
    p += strlen(pat);
    return strtol(p, NULL, 10);
}

static void handle_command(const char *json) {
    long id = find_json_int(json, "id", 0);
    char cmd[64] = "";
    if (!find_json_str(json, "cmd", cmd, sizeof(cmd))) return;

    char *buf = NULL;
    size_t cap = 0, len = 0;
    char hdr[128];

    if (strcmp(cmd, "ping") == 0) {
        snprintf(hdr, sizeof(hdr), "{\"id\":%ld,\"ok\":true,\"version\":\"%s\",\"pid\":%lu}",
                 id, BRIDGE_VERSION, GetCurrentProcessId());
        append_str(&buf, &cap, &len, hdr);
    } else if (strcmp(cmd, "quit") == 0) {
        snprintf(hdr, sizeof(hdr), "{\"id\":%ld,\"ok\":true}", id);
        append_str(&buf, &cap, &len, hdr);
        send_line(buf);
        free(buf);
        PostQuitMessage(0);
        return;
    } else if (strcmp(cmd, "getFocus") == 0) {
        HWND target = NULL;
        LONG idChild = CHILDID_SELF;
        ULONG_PTR htree = 0;
        resolve_effective_focus(&target, &idChild, &htree);
        /* Ownership: the other agent reads this focus target's controls
         * correctly, we would only produce garbled names. Stay silent —
         * wine-a11y-sock relays whichever agent owns the window, and falls
         * back to a null node if neither answers. */
        if (target && IsWindow(target) && !hwnd_matches_bitness(target)) {
            return;
        }
        snprintf(hdr, sizeof(hdr), "{\"id\":%ld,\"ok\":true,\"node\":", id);
        append_str(&buf, &cap, &len, hdr);
        serialize_node_full(target, OBJID_CLIENT, idChild, htree, NULL,
                            &buf, &cap, &len, &g_last_reported);
        append_str(&buf, &cap, &len, "}");
    } else if (strcmp(cmd, "getNode") == 0) {
        char hstr[64] = "";
        char istr[64] = "";
        find_json_str(json, "hwnd", hstr, sizeof(hstr));
        find_json_str(json, "itemHandle", istr, sizeof(istr));
        HWND hwnd = parse_hwnd(hstr);
        LONG idChild = find_json_int(json, "idChild", CHILDID_SELF);
        ULONG_PTR htree = parse_uptr(istr);
        if (hwnd && IsWindow(hwnd) && !hwnd_matches_bitness(hwnd)) return; /* other agent's window */
        snprintf(hdr, sizeof(hdr), "{\"id\":%ld,\"ok\":true,\"node\":", id);
        append_str(&buf, &cap, &len, hdr);
        serialize_node_full(hwnd, OBJID_CLIENT, idChild, htree, NULL, &buf, &cap, &len, NULL);
        append_str(&buf, &cap, &len, "}");
    } else if (strcmp(cmd, "getParent") == 0) {
        char hstr[64] = "";
        char istr[64] = "";
        find_json_str(json, "hwnd", hstr, sizeof(hstr));
        find_json_str(json, "itemHandle", istr, sizeof(istr));
        HWND hwnd = parse_hwnd(hstr);
        LONG idChild = find_json_int(json, "idChild", CHILDID_SELF);
        ULONG_PTR htree = parse_uptr(istr);
        if (hwnd && IsWindow(hwnd) && !hwnd_matches_bitness(hwnd)) return; /* other agent's window */
        HWND parent = (idChild != CHILDID_SELF || htree != 0) ? hwnd : (hwnd ? GetParent(hwnd) : NULL);
        snprintf(hdr, sizeof(hdr), "{\"id\":%ld,\"ok\":true,\"node\":", id);
        append_str(&buf, &cap, &len, hdr);
        serialize_node(parent, OBJID_CLIENT, CHILDID_SELF, &buf, &cap, &len);
        append_str(&buf, &cap, &len, "}");
    } else if (strcmp(cmd, "getChildren") == 0) {
        char hstr[64] = "";
        find_json_str(json, "hwnd", hstr, sizeof(hstr));
        HWND hwnd = parse_hwnd(hstr);
        LONG idChild = find_json_int(json, "idChild", CHILDID_SELF);
        if (hwnd && IsWindow(hwnd) && !hwnd_matches_bitness(hwnd)) return; /* other agent's window */
        snprintf(hdr, sizeof(hdr), "{\"id\":%ld,\"ok\":true,\"nodes\":[", id);
        append_str(&buf, &cap, &len, hdr);
        if (hwnd && IsWindow(hwnd) && idChild == CHILDID_SELF) {
            wchar_t cls[128] = L"";
            GetClassNameW(hwnd, cls, 128);
            int first = 1;
            if (!enum_win32_control_children(hwnd, cls, &buf, &cap, &len, &first)) {
                HWND ch = GetWindow(hwnd, GW_CHILD);
                if (ch) {
                    int limit = 200;
                    while (ch && limit-- > 0) {
                        if (!first) append_str(&buf, &cap, &len, ",");
                        first = 0;
                        serialize_node(ch, OBJID_CLIENT, CHILDID_SELF, &buf, &cap, &len);
                        ch = GetWindow(ch, GW_HWNDNEXT);
                    }
                } else {
                    enum_uia_children(hwnd, &buf, &cap, &len, &first);
                }
            }
        }
        append_str(&buf, &cap, &len, "]}");
    } else if (strcmp(cmd, "doAction") == 0) {
        char hstr[64] = "";
        char istr[64] = "";
        find_json_str(json, "hwnd", hstr, sizeof(hstr));
        find_json_str(json, "itemHandle", istr, sizeof(istr));
        HWND hwnd = parse_hwnd(hstr);
        LONG idChild = find_json_int(json, "idChild", CHILDID_SELF);
        ULONG_PTR htree = parse_uptr(istr);
        if (hwnd && IsWindow(hwnd) && !hwnd_matches_bitness(hwnd)) return; /* other agent's window */
        BOOL ok = FALSE;
        if (hwnd && IsWindow(hwnd)) {
            wchar_t cls[128] = L"";
            GetClassNameW(hwnd, cls, 128);
            ok = do_win32_control_action(hwnd, cls, idChild, htree);
            if (!ok) {
                IAccessible *ia = NULL;
                if (SUCCEEDED(AccessibleObjectFromWindow(hwnd, OBJID_CLIENT, &IID_IAccessible, (void **)&ia)) && ia) {
                    VARIANT v;
                    VariantInit(&v);
                    v.vt = VT_I4;
                    v.lVal = idChild;
                    if (SUCCEEDED(IAccessible_accDoDefaultAction(ia, v))) ok = TRUE;
                    IAccessible_Release(ia);
                }
            }
            if (!ok) {
                ok = do_uia_action(hwnd, idChild);
            }
            if (!ok && idChild == CHILDID_SELF) {
                PostMessageW(hwnd, BM_CLICK, 0, 0);
                ok = TRUE;
            }
        }
        snprintf(hdr, sizeof(hdr), "{\"id\":%ld,\"ok\":%s}", id, ok ? "true" : "false");
        append_str(&buf, &cap, &len, hdr);
    } else if (strcmp(cmd, "setSel") == 0) {
        char hstr[64] = "";
        find_json_str(json, "hwnd", hstr, sizeof(hstr));
        HWND hwnd = parse_hwnd(hstr);
        long s = find_json_int(json, "start", 0);
        long e = find_json_int(json, "end", 0);
        if (hwnd && IsWindow(hwnd) && !hwnd_matches_bitness(hwnd)) return; /* other agent's window */
        BOOL ok = FALSE;
        if (hwnd && IsWindow(hwnd)) {
            SendMessageTimeoutW(hwnd, EM_SETSEL, (WPARAM)s, (LPARAM)e, SMTO_ABORTIFHUNG, 150, NULL);
            ok = TRUE;
        }
        snprintf(hdr, sizeof(hdr), "{\"id\":%ld,\"ok\":%s}", id, ok ? "true" : "false");
        append_str(&buf, &cap, &len, hdr);
    } else if (strcmp(cmd, "setValue") == 0) {
        char hstr[64] = "";
        char vstr[1024] = "";
        find_json_str(json, "hwnd", hstr, sizeof(hstr));
        find_json_str(json, "value", vstr, sizeof(vstr));
        HWND hwnd = parse_hwnd(hstr);
        LONG idChild = find_json_int(json, "idChild", CHILDID_SELF);
        if (hwnd && IsWindow(hwnd) && !hwnd_matches_bitness(hwnd)) return; /* other agent's window */
        BOOL ok = FALSE;
        if (hwnd && IsWindow(hwnd)) {
            wchar_t wval[1024];
            MultiByteToWideChar(CP_UTF8, 0, vstr, -1, wval, 1024);
            wval[1023] = L'\0';
            wchar_t cls[128] = L"";
            GetClassNameW(hwnd, cls, 128);
            ok = set_win32_control_value(hwnd, cls, wval);
            if (!ok) ok = set_uia_value(hwnd, idChild, wval);
        }
        snprintf(hdr, sizeof(hdr), "{\"id\":%ld,\"ok\":%s}", id, ok ? "true" : "false");
        append_str(&buf, &cap, &len, hdr);
    } else {
        snprintf(hdr, sizeof(hdr), "{\"id\":%ld,\"ok\":false,\"error\":\"unknown_cmd\"}", id);
        append_str(&buf, &cap, &len, hdr);
    }

    if (buf) {
        send_line(buf);
        free(buf);
    }
}

/* --- Stdin reader background thread --- */

static DWORD WINAPI stdio_thread_proc(LPVOID arg) {
    (void)arg;
    char line[4096];
    size_t pos = 0;
    BOOL overflow = FALSE;
    char buf[1024];

    while (g_running) {
        DWORD nread = 0;
        if (!ReadFile(g_stdin_handle, buf, sizeof(buf), &nread, NULL) || nread == 0) {
            break;
        }
        for (DWORD i = 0; i < nread; i++) {
            char ch = buf[i];
            if (ch == '\n') {
                if (!overflow && pos > 0) {
                    line[pos] = '\0';
                    char *copy = _strdup(line);
                    if (copy) {
                        if (!PostThreadMessageW(g_main_tid, WM_CLIENT_CMD, 0, (LPARAM)copy)) {
                            free(copy);
                        }
                    }
                }
                pos = 0;
                overflow = FALSE;
            } else if (ch != '\r' && !overflow) {
                if (pos + 1 < sizeof(line)) {
                    line[pos++] = ch;
                } else {
                    overflow = TRUE;
                }
            }
        }
    }
    g_running = 0;
    PostThreadMessageW(g_main_tid, WM_QUIT, 0, 0);
    return 0;
}

/* --- BlindGameTalk stand-in window --------------------------------------- */

/* Tolk, SRAL and friends probe for NVDA with FindWindow(L"wxWindowClassNR",
 * L"NVDA") before they trust the NVDA Controller RPC, and several engines
 * additionally check the system screen-reader flag. Keep a real, never-shown
 * top-level window (FindWindow skips message-only ones) and set the flag,
 * exactly like the BlindGameTalk stand-in does. */
static void set_screen_reader(BOOL on) {
    SystemParametersInfoW(SPI_SETSCREENREADER, on, NULL, SPIF_SENDCHANGE);
}

static LRESULT CALLBACK fake_nvda_wnd_proc(HWND hwnd, UINT msg, WPARAM wParam, LPARAM lParam) {
    switch (msg) {
        case WM_QUERYENDSESSION:
            return TRUE;
        case WM_ENDSESSION:
            if (wParam) set_screen_reader(FALSE);
            return 0;
        case WM_CLOSE:
            DestroyWindow(hwnd);
            return 0;
        case WM_DESTROY:
            if (g_fake_nvda_wnd == hwnd) g_fake_nvda_wnd = NULL;
            return 0;
    }
    return DefWindowProcW(hwnd, msg, wParam, lParam);
}

static void create_fake_nvda_window(HINSTANCE inst) {
    WNDCLASSW wc;
    memset(&wc, 0, sizeof(wc));
    wc.lpfnWndProc = fake_nvda_wnd_proc;
    wc.hInstance = inst;
    wc.lpszClassName = L"wxWindowClassNR";
    RegisterClassW(&wc);
    /* Hidden from the user (WS_EX_TOOLWINDOW, never shown), visible to
     * FindWindow probes — the way the Mac stand-in and BlindGameTalk do it. */
    g_fake_nvda_wnd = CreateWindowExW(WS_EX_TOOLWINDOW, L"wxWindowClassNR", L"NVDA",
                                      WS_POPUP, 0, 0, 0, 0, NULL, NULL, inst, NULL);
    if (g_fake_nvda_wnd) {
        set_screen_reader(TRUE);
    } else {
        fprintf(stderr, "wine-a11y-bridge: fake NVDA window failed (%lu)\n",
                (unsigned long)GetLastError());
        fflush(stderr);
    }
}

/* --- WoW64 hooks -----------------------------------------------------------
 *
 * Each agent installs the hooks for its own bitness directly: the 64-bit
 * build loads wine-a11y-hook.dll, the 32-bit build loads wine-a11y-hook32.dll
 * (both sit next to the agent executable). A global hook DLL loads only into
 * processes of its own bitness, which is what makes the two-agent setup
 * cover every program in the prefix.
 */

static HMODULE load_own_hook_dll(wchar_t *dll_name) {
    wchar_t exe_path[MAX_PATH] = L"";
    if (GetModuleFileNameW(NULL, exe_path, MAX_PATH) <= 0) return NULL;
    wchar_t *slash = wcsrchr(exe_path, L'\\');
    if (!slash) return NULL;
    wcscpy(slash + 1, dll_name);
    return LoadLibraryW(exe_path);
}

static int agent_init(void) {

#ifndef _WIN64
    /* A 32-bit-only Wine (no syswow64, e.g. an old pure-32 prefix) has no
     * 64-bit agent to share the work with: every window is ours. */
    {
        wchar_t wowdir[MAX_PATH];
        if (GetSystemWow64DirectoryW(wowdir, MAX_PATH) == 0) {
            g_handles_all = TRUE;
        }
    }
#endif

    g_inst_mutex = CreateMutexW(NULL, TRUE, BRIDGE_MUTEX_NAME);
    if (g_inst_mutex && GetLastError() == ERROR_ALREADY_EXISTS) {
        HWND old_wnd = FindWindowExW(HWND_MESSAGE, NULL, BRIDGE_WND_CLASS, NULL);
        if (old_wnd) {
            PostMessageW(old_wnd, WM_CLOSE, 0, 0);
        }
        if (WaitForSingleObject(g_inst_mutex, 2500) != WAIT_OBJECT_0) {
            CloseHandle(g_inst_mutex);
            return 0;
        }
    }

    /* One-time init: agent_init may retry (single-instance mutex races), so
     * guard the CRITICAL_SECTION against double initialization. */
    static int io_started = 0;
    if (!io_started) {
        io_started = 1;
        InitializeCriticalSection(&g_io_lock);
        g_main_tid = GetCurrentThreadId();
    }
    memset(&g_last_reported, 0, sizeof(g_last_reported));

    CoInitializeEx(NULL, COINIT_APARTMENTTHREADED);
    CoCreateInstance(&CLSID_CUIAutomation, NULL, CLSCTX_INPROC_SERVER,
                     &IID_IUIAutomation, (void **)&g_uia);

    g_ring_map = CreateFileMappingW(INVALID_HANDLE_VALUE, NULL, PAGE_READWRITE, 0,
                                    sizeof(HookRingBuffer), RING_NAME);
    if (g_ring_map) {
        g_ring = (HookRingBuffer *)MapViewOfFile(g_ring_map, FILE_MAP_ALL_ACCESS, 0, 0, sizeof(HookRingBuffer));
        if (g_ring) memset(g_ring, 0, sizeof(HookRingBuffer));
    }

    g_ctrl_ring_map = CreateFileMappingW(INVALID_HANDLE_VALUE, NULL, PAGE_READWRITE, 0,
                                         sizeof(CtrlRingBuffer), CTRL_RING_NAME);
    if (g_ctrl_ring_map) {
        g_ctrl_ring = (CtrlRingBuffer *)MapViewOfFile(g_ctrl_ring_map, FILE_MAP_ALL_ACCESS, 0, 0, sizeof(CtrlRingBuffer));
        if (g_ctrl_ring) memset(g_ctrl_ring, 0, sizeof(CtrlRingBuffer));
    }

    WNDCLASSW wc;
    memset(&wc, 0, sizeof(wc));
    wc.lpfnWndProc = bridge_wnd_proc;
    wc.hInstance = GetModuleHandleW(NULL);
    wc.lpszClassName = BRIDGE_WND_CLASS;
    RegisterClassW(&wc);
    g_msg_wnd = CreateWindowExW(0, BRIDGE_WND_CLASS, L"", 0, 0, 0, 0, 0,
                                 HWND_MESSAGE, NULL, wc.hInstance, NULL);

    /* BlindGameTalk stand-in: the hidden "NVDA" window + screen-reader flag
     * that Tolk/SRAL/nvdaControllerClient-style programs probe for. Both
     * agents keep one; whichever survives serves the probes. */
    create_fake_nvda_window(wc.hInstance);

    /* In-process hooks for this agent's bitness (64-bit: wine-a11y-hook.dll,
     * 32-bit: wine-a11y-hook32.dll). */
#ifdef _WIN64
    g_hook_dll_mod = load_own_hook_dll(L"wine-a11y-hook.dll");
#else
    g_hook_dll_mod = load_own_hook_dll(L"wine-a11y-hook32.dll");
#endif
    if (g_hook_dll_mod) {
        HOOKPROC hp = (HOOKPROC)GetProcAddress(g_hook_dll_mod, "wine_menu_hook_proc");
        if (hp) {
            g_menu_hook = SetWindowsHookExW(WH_CALLWNDPROC, hp, g_hook_dll_mod, 0);
        }
        HOOKPROC gp = (HOOKPROC)GetProcAddress(g_hook_dll_mod, "wine_getmsg_hook_proc");
        if (gp) {
            g_getmsg_hook = SetWindowsHookExW(WH_GETMESSAGE, gp, g_hook_dll_mod, 0);
        }
    }

    g_event_hook = SetWinEventHook(
        EVENT_MIN, EVENT_MAX, NULL, win_event_proc,
        0, 0, WINEVENT_OUTOFCONTEXT
    );

    /* Only the 64-bit agent hosts the NVDA Controller RPC server (the way
     * real NVDA does: the controller interfaces live in nvda.exe, and 32-bit
     * clients reach them through bitness-agnostic ncalrpc). The 32-bit
     * (WoW64) agent is built with -DAGENT_NO_RPC and skips it entirely. */
#ifndef AGENT_NO_RPC
    start_nvda_rpc_server();
#endif

    /* stdio pipes are the one and only transport (the v0.9 mechanism): the
     * Linux supervisor spawned us with pipe stdin/stdout, so requests come
     * in on stdin and responses/events go out on stdout. */
    g_stdin_handle = GetStdHandle(STD_INPUT_HANDLE);
    g_stdout_handle = GetStdHandle(STD_OUTPUT_HANDLE);
    g_io_thread = CreateThread(NULL, 0, stdio_thread_proc, NULL, 0, NULL);
    fprintf(stderr, "wine-a11y-bridge stdio ready (version=%s hook=%p uia=%p)\n",
            BRIDGE_VERSION, (void *)g_event_hook, (void *)g_uia);
    fflush(stderr);
    return 1;
}

static void agent_run(void) {
    MSG msg;
    while (GetMessageW(&msg, NULL, 0, 0) > 0) {
        if (msg.message == WM_CLIENT_CMD && msg.lParam) {
            char *cmd = (char *)msg.lParam;
            handle_command(cmd);
            free(cmd);
        } else {
            TranslateMessage(&msg);
            DispatchMessageW(&msg);
        }
    }
}

/* Teardown shared by the stdio, direct-link and service modes. */
static void agent_cleanup(void) {
    g_running = 0;
#ifndef AGENT_NO_RPC
    stop_nvda_rpc_server();
#endif
    if (g_fake_nvda_wnd) {
        DestroyWindow(g_fake_nvda_wnd);
        g_fake_nvda_wnd = NULL;
    }
    set_screen_reader(FALSE);
    rmem_cleanup_all();
    if (g_getmsg_hook) UnhookWindowsHookEx(g_getmsg_hook);
    if (g_menu_hook) UnhookWindowsHookEx(g_menu_hook);
    if (g_hook_dll_mod) FreeLibrary(g_hook_dll_mod);
    if (g_msg_wnd) {
        DestroyWindow(g_msg_wnd);
    }
    if (g_ctrl_ring) UnmapViewOfFile(g_ctrl_ring);
    if (g_ctrl_ring_map) CloseHandle(g_ctrl_ring_map);
    if (g_ring) UnmapViewOfFile(g_ring);
    if (g_ring_map) CloseHandle(g_ring_map);
    if (g_event_hook) UnhookWinEvent(g_event_hook);
    if (g_io_thread) CloseHandle(g_io_thread);
    if (g_uia) IUIAutomation_Release(g_uia);
    CoUninitialize();
    DeleteCriticalSection(&g_io_lock);
    if (g_inst_mutex) {
        ReleaseMutex(g_inst_mutex);
        CloseHandle(g_inst_mutex);
    }
}

/* --- diagnostic log (agent-diag.log next to this exe) --------------------- */

static wchar_t g_diag_path_w[MAX_PATH] = L"";

static const char *diag_role(void) {
#ifdef _WIN64
    if (g_service_mode) return "service-beacon-64";
    return "agent64";
#else
    if (g_service_mode) return "service-beacon-32";
    return "agent32";
#endif
}

static void diag_log(const char *fmt, ...) {
    if (!g_diag_path_w[0]) return;
    FILE *f = _wfopen(g_diag_path_w, L"a");
    if (!f) return;
    SYSTEMTIME st;
    GetLocalTime(&st);
    fprintf(f, "[%02u:%02u:%02u.%03u] %s: ", (unsigned)st.wHour,
            (unsigned)st.wMinute, (unsigned)st.wSecond,
            (unsigned)st.wMilliseconds, diag_role());
    va_list ap;
    va_start(ap, fmt);
    vfprintf(f, fmt, ap);
    va_end(ap);
    fputc('\n', f);
    fclose(f);
}

static void setup_diag_path(void) {
    /* The diag log lives at C:\agent-diag.log — the root of drive_c, which
     * is always writable in every Wine/Proton/CrossOver prefix. On the
     * Linux side this is <prefix>/drive_c/agent-diag.log. The log records
     * every service start, flag write, and error — it is the user's primary
     * diagnostic inside the prefix. */
    _snwprintf(g_diag_path_w, MAX_PATH - 1, L"C:\\agent-diag.log");
    g_diag_path_w[MAX_PATH - 1] = L'\0';
}

/* --- Windows service plumbing (rpc-bridge + BlindGameTalk pattern) --------
 *
 * --service-install registers the running agent executable as an auto-start
 * service in THIS prefix (CreateService -> HKLM\System\CurrentControlSet\
 * Services\OrcaWineBridge); installing over an older copy repairs the
 * registered ImagePath and keeps Start=2, and --service-remove stops and
 * deletes it again. The prefix's own services.exe starts the service the
 * next time wineserver boots — before any game process exists — which is
 * exactly what makes Proton, Bottles, Lutris and CrossOver prefixes behave
 * like plain .wine. The service is started ONLY by services.exe auto-start
 * (Start=2): there is no manual-start path anywhere.
 *
 * The service process is ONLY a beacon: it writes the service flag file
 * inside the prefix the moment it comes up — that flag IS the service's
 * message, and the Linux supervisor's event-driven wait triggers the stdio
 * pipe agent spawn (the v0.9 transport) on it. It runs the prefix-idle
 * watcher itself; when the last game is gone it deletes the flag — the
 * supervisor sees the flag disappear and takes its agents down, so
 * wineserver and the prefix can shut down. The service never spawns
 * children and never opens a socket.
 *
 * Stopping: SCM stop, prefix shutdown and the idle watcher all converge
 * through the named "Local\OrcaWineBridgeSvcStop" event; the flag is
 * cleared before SERVICE_STOPPED is reported, so closing the game lets the
 * prefix (and the wineserver) shut down.
 */

static const wchar_t WBR_SVC_STOP_EVENT[] = L"Local\\OrcaWineBridgeSvcStop";

static DWORD WINAPI service_handler_ex(DWORD control, DWORD evtype, LPVOID evdata, LPVOID ctx) {
    (void)evtype; (void)evdata; (void)ctx;
    switch (control) {
        case SERVICE_CONTROL_STOP:
        case SERVICE_CONTROL_SHUTDOWN:
            InterlockedExchange(&g_service_stop, 1);
            if (g_svc_stop_event) SetEvent(g_svc_stop_event);
            if (g_svc_handle) {
                g_svc_status.dwCurrentState = SERVICE_STOP_PENDING;
                g_svc_status.dwWaitHint = 30000;
                SetServiceStatus(g_svc_handle, &g_svc_status);
            }
            return NO_ERROR;
        default:
            return NO_ERROR;
    }
}

static void report_svc_state(DWORD state) {
    if (!g_svc_handle) return;
    g_svc_status.dwCurrentState = state;
    SetServiceStatus(g_svc_handle, &g_svc_status);
}

/* The service's announcement flag: a small file written INSIDE the prefix
 * (drive_c\windows\orca-bridge-svc.flag, derived from this exe's own
 * location so system32 and syswow64 installs both land in the same
 * windows directory). Its existence IS the "service is up" message the
 * Linux supervisor's event-driven wait triggers on; deleting it is the
 * "prefix closing" message. Contents are informational only. */
static wchar_t g_svc_flag_path_w[MAX_PATH] = L"";

static BOOL svc_flag_path_init(void) {
    if (g_svc_flag_path_w[0]) return TRUE;
    wchar_t exe[MAX_PATH];
    if (!GetModuleFileNameW(NULL, exe, MAX_PATH)) return FALSE;
    wchar_t *cut = NULL;
    for (wchar_t *p = exe; (p = wcschr(p, L'\\')) != NULL; p++) {
        if (_wcsnicmp(p, L"\\system32", 9) == 0 || _wcsnicmp(p, L"\\syswow64", 9) == 0) {
            cut = p;
        }
    }
    if (cut) *cut = L'\0';
    else {
        wchar_t *slash = wcsrchr(exe, L'\\');
        if (!slash) return FALSE;
        *slash = L'\0';
    }
    _snwprintf(g_svc_flag_path_w, MAX_PATH - 1, L"%s\\orca-bridge-svc.flag", exe);
    g_svc_flag_path_w[MAX_PATH - 1] = L'\0';
    return TRUE;
}

static BOOL svc_flag_write(void) {
    if (!svc_flag_path_init()) return FALSE;
    FILE *f = _wfopen(g_svc_flag_path_w, L"w");
    if (!f) return FALSE;
    fprintf(f, "ORCA-WINE-BRIDGE-SERVICE\nsock=%s\nversion=%s\npid=%lu\n",
            g_sock_path, BRIDGE_VERSION, (unsigned long)GetCurrentProcessId());
    fclose(f);
    diag_log("service flag written (%ls)", g_svc_flag_path_w);
    return TRUE;
}

static void svc_flag_clear(void) {
    if (!g_svc_flag_path_w[0]) return;
    DeleteFileW(g_svc_flag_path_w);
    diag_log("service flag cleared (%ls)", g_svc_flag_path_w);
}

static void WINAPI service_main(DWORD argc, LPWSTR *argv) {
    (void)argc; (void)argv;
    g_svc_handle = RegisterServiceCtrlHandlerExW(L"OrcaWineBridge", service_handler_ex, NULL);
    if (!g_svc_handle) {
        diag_log("service: RegisterServiceCtrlHandlerEx FAILED %lu", (unsigned long)GetLastError());
        return;
    }
    g_svc_status.dwServiceType = SERVICE_WIN32_OWN_PROCESS;
    g_svc_status.dwServiceSpecificExitCode = 0;
    g_svc_status.dwControlsAccepted = SERVICE_ACCEPT_STOP | SERVICE_ACCEPT_SHUTDOWN;
    g_svc_status.dwWaitHint = 10000;
    report_svc_state(SERVICE_START_PENDING);

    g_svc_stop_event = CreateEventW(NULL, TRUE, FALSE, WBR_SVC_STOP_EVENT);
    diag_log("service starting (services.exe) — beacon mode, no children, no sockets");

    /* Announce the bridge: write the service flag INSIDE the prefix. This
     * flag IS the service's message to the Linux supervisor — the moment it
     * appears, the supervisor spawns the stdio pipe agents (the v0.9
     * transport). services.exe auto-started us at wineserver boot, so in
     * the usual case the flag is on disk long before any supervisor runs.
     * If the flag write fails (e.g. system32 is read-only in a Proton
     * prefix), try C:\windows\ as a fallback. */
    if (!svc_flag_write()) {
        DWORD err = GetLastError();
        diag_log("service: flag write failed in system32 (err=%lu), trying C:\\windows\\", (unsigned long)err);
        /* Reinit the flag path to C:\windows\ */
        _snwprintf(g_svc_flag_path_w, MAX_PATH - 1, L"C:\\windows\\orca-bridge-svc.flag");
        g_svc_flag_path_w[MAX_PATH - 1] = L'\0';
        if (!svc_flag_write()) {
            diag_log("service: flag write FAILED in C:\\windows\\ too (err=%lu)", (unsigned long)GetLastError());
        }
    }
    report_svc_state(SERVICE_RUNNING);
    diag_log("service running (state=SERVICE_RUNNING)");

    /* The service runs the prefix-idle watcher itself now (it has no agent
     * children): when the last game is gone the watcher fires the same
     * named stop event an SCM stop uses, the flag is deleted, and the
     * supervisor — which watches the flag — takes its agents down too. */
    HANDLE idle_thread = CreateThread(NULL, 0, idle_watch_thread_proc, NULL, 0, NULL);
    (void)idle_thread;
    WaitForSingleObject(g_svc_stop_event, INFINITE);
    diag_log("service stopping (stop event / prefix idle)");

    svc_flag_clear();
    if (g_svc_stop_event) {
        CloseHandle(g_svc_stop_event);
        g_svc_stop_event = NULL;
    }
    g_svc_status.dwServiceSpecificExitCode = 0;
    report_svc_state(SERVICE_STOPPED);
}

static int service_install(void) {
    wchar_t exe[MAX_PATH];
    if (!GetModuleFileNameW(NULL, exe, MAX_PATH)) {
        fprintf(stderr, "wine-a11y-bridge: GetModuleFileName failed %lu\n", (unsigned long)GetLastError());
        fflush(stderr);
        return 2;
    }
    wchar_t sock_w[512];
    MultiByteToWideChar(CP_UTF8, 0, g_sock_path, -1, sock_w, 512);
    wchar_t image[2200];
    _snwprintf(image, 2199, L"\"%s\" --service --sock \"%s\"", exe, sock_w);
    image[2199] = L'\0';
    SC_HANDLE scm = OpenSCManagerW(NULL, NULL, SC_MANAGER_CREATE_SERVICE);
    if (!scm) {
        fprintf(stderr, "wine-a11y-bridge: OpenSCManager failed %lu\n", (unsigned long)GetLastError());
        fflush(stderr);
        return 2;
    }
    SC_HANDLE svc = CreateServiceW(scm, L"OrcaWineBridge",
                                   L"Orca Wine Accessibility Bridge",
                                   SERVICE_ALL_ACCESS, SERVICE_WIN32_OWN_PROCESS,
                                   SERVICE_AUTO_START, SERVICE_ERROR_NORMAL,
                                   image, NULL, NULL, NULL, NULL, NULL);
    if (!svc) {
        DWORD err = GetLastError();
        if (err == ERROR_SERVICE_EXISTS) {
            /* Repair, exactly like the reference's --install-service: an
             * older install may point at a stale agent path or a lost
             * --sock argument — re-point the ImagePath, keep Start=2. */
            SC_HANDLE old = OpenServiceW(scm, L"OrcaWineBridge", SERVICE_CHANGE_CONFIG);
            if (old && ChangeServiceConfigW(old, SERVICE_NO_CHANGE, SERVICE_NO_CHANGE,
                                            SERVICE_NO_CHANGE, image, NULL, NULL,
                                            NULL, NULL, NULL, NULL)) {
                CloseServiceHandle(old);
                fprintf(stderr, "wine-a11y-bridge: OrcaWineBridge service repaired (auto start)\n");
                fflush(stderr);
                CloseServiceHandle(scm);
                return 0;
            }
            fprintf(stderr, "wine-a11y-bridge: service exists; repair failed %lu\n",
                    (unsigned long)GetLastError());
            fflush(stderr);
            CloseServiceHandle(scm);
            return 0;
        }
        CloseServiceHandle(scm);
        fprintf(stderr, "wine-a11y-bridge: CreateService failed %lu\n", (unsigned long)err);
        fflush(stderr);
        return 3;
    }
    CloseServiceHandle(svc);
    CloseServiceHandle(scm);
    diag_log("service installed (auto start): %ls", image);
    fprintf(stderr, "wine-a11y-bridge: OrcaWineBridge service installed (auto start)\n");
    fflush(stderr);
    return 0;
}

/* --service-remove: stop (best effort) and delete the service. */
static int service_remove(void) {
    SC_HANDLE scm = OpenSCManagerW(NULL, NULL, SC_MANAGER_ALL_ACCESS);
    if (!scm) {
        fprintf(stderr, "wine-a11y-bridge: OpenSCManager failed %lu\n",
                (unsigned long)GetLastError());
        fflush(stderr);
        return 2;
    }
    SC_HANDLE svc = OpenServiceW(scm, L"OrcaWineBridge", SERVICE_STOP | DELETE);
    if (!svc) {
        fprintf(stderr, "wine-a11y-bridge: OrcaWineBridge service not installed\n");
        fflush(stderr);
        CloseServiceHandle(scm);
        return 0;
    }
    SERVICE_STATUS st;
    if (!ControlService(svc, SERVICE_CONTROL_STOP, &st)) {
        fprintf(stderr, "wine-a11y-bridge: service stop skipped (%lu)\n",
                (unsigned long)GetLastError());
        fflush(stderr);
    }
    if (!DeleteService(svc)) {
        fprintf(stderr, "wine-a11y-bridge: DeleteService failed %lu\n",
                (unsigned long)GetLastError());
        fflush(stderr);
    } else {
        fprintf(stderr, "wine-a11y-bridge: OrcaWineBridge service removed\n");
        fflush(stderr);
    }
    CloseServiceHandle(svc);
    CloseServiceHandle(scm);
    return 0;
}

/* --- Prefix-idle auto-stop ------------------------------------------------
 *
 * The service must NOT keep the prefix alive: when the user closes the game
 * (Steam or any launcher), wineserver has to exit so the Proton prefix can
 * shut down. The watcher runs inside the SERVICE (the beacon) and
 * enumerates the prefix's processes every 5 s; when nothing but wine's own
 * system processes and the bridge agents remain for three consecutive
 * scans (after a 60 s boot grace), it fires the same named stop event an
 * SCM stop uses — the service deletes its flag and reports stopped, and
 * the Linux supervisor (watching the flag) exits with its agents. */

static int exe_in_idle_allowlist(const char *exe) {
    static const char *const allow[] = {
        "services.exe", "rpcss.exe", "svchost.exe", "plugplay.exe",
        "winedevice.exe", "explorer.exe", "conhost.exe", "wineboot.exe",
        "winecfg.exe", "regsvr32.exe", "msiexec.exe", "winevdm.exe",
        "cmd.exe", "nvda.exe", "wine-a11y-bridge.exe", "wine-a11y-bridge32.exe",
        "wineboot-update.exe",
        NULL,
    };
    char lower[260];
    size_t n = strlen(exe);
    if (n >= sizeof(lower)) return 0;
    for (size_t i = 0; i <= n; i++) {
        char ch = exe[i];
        lower[i] = (ch >= 'A' && ch <= 'Z') ? (char)(ch - 'A' + 'a') : ch;
    }
    for (int i = 0; allow[i]; i++) {
        if (strcmp(lower, allow[i]) == 0) return 1;
    }
    return 0;
}

static int idle_non_system_processes(void) {
    HANDLE snap = CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0);
    if (snap == INVALID_HANDLE_VALUE) return 1; /* cannot tell — keep running */
    int others = 0;
    PROCESSENTRY32W pe;
    memset(&pe, 0, sizeof(pe));
    pe.dwSize = sizeof(pe);
    if (Process32FirstW(snap, &pe)) {
        do {
            char name[260];
            WideCharToMultiByte(CP_UTF8, 0, pe.szExeFile, -1, name, (int)sizeof(name), NULL, NULL);
            if (!exe_in_idle_allowlist(name)) others++;
        } while (Process32NextW(snap, &pe));
    }
    CloseHandle(snap);
    return others;
}

static DWORD WINAPI idle_watch_thread_proc(LPVOID arg) {
    (void)arg;
    /* Boot grace: Proton setup, wineboot and launcher first-runs spawn real
     * processes before the game appears. */
    Sleep(60000);
    int quiet = 0;
    while (g_running && !g_service_stop) {
        Sleep(5000);
        if (!g_running || g_service_stop) break;
        if (idle_non_system_processes() > 0) {
            quiet = 0;
            continue;
        }
        if (++quiet >= 3) {
            fprintf(stderr, "wine-a11y-bridge: prefix idle — service exiting so the prefix can close\n");
            fflush(stderr);
            InterlockedExchange(&g_service_stop, 1);
            g_running = 0;
            if (g_svc_stop_event) SetEvent(g_svc_stop_event);
            break;
        }
    }
    return 0;
}

int main(int argc, char **argv) {
    for (int i = 1; i < argc; i++) {
        if (strcmp(argv[i], "--service") == 0) {
            g_service_mode = 1;
        } else if (strcmp(argv[i], "--service-install") == 0) {
            g_install_requested = 1;
        } else if (strcmp(argv[i], "--service-remove") == 0) {
            g_remove_requested = 1;
        } else if (strcmp(argv[i], "--sock") == 0 && i + 1 < argc) {
            snprintf(g_sock_path, sizeof(g_sock_path), "%s", argv[++i]);
        }
    }
    setup_diag_path();
    if (g_install_requested) {
        diag_log("service-install invoked (sock=%s)", g_sock_path);
        return service_install();
    }
    if (g_remove_requested) {
        diag_log("service-remove invoked");
        return service_remove();
    }
    if (g_service_mode) {
        SERVICE_TABLE_ENTRYW table[2];
        table[0].lpServiceName = (LPWSTR)L"OrcaWineBridge";
        table[0].lpServiceProc = service_main;
        table[1].lpServiceName = NULL;
        table[1].lpServiceProc = NULL;
        if (!StartServiceCtrlDispatcherW(table)) {
            diag_log("StartServiceCtrlDispatcher failed %lu", (unsigned long)GetLastError());
            fprintf(stderr, "wine-a11y-bridge: StartServiceCtrlDispatcher failed %lu\n",
                    (unsigned long)GetLastError());
            fflush(stderr);
            return 1;
        }
        return 0;
    }
    /* agent_init can transiently fail (a same-bitness instance still holds
     * the single-instance mutex while it exits). Retrying instead of
     * exiting keeps the service alive — one lost race must not leave the
     * prefix without a bridge until the next wineserver boot. */
    int inited = 0;
    for (int tries = 0; tries < 45 && !g_service_stop; tries++) {
        if (agent_init()) {
            inited = 1;
            break;
        }
        diag_log("agent_init failed (try %d/45) — retrying in 2 s", tries + 1);
        Sleep(2000);
    }
    if (!inited) {
        diag_log("agent_init never succeeded — exiting");
        return 0;
    }
    agent_run();
    agent_cleanup();
    diag_log("agent exiting");
    return 0;
}
