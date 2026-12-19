/*
 * bridge_snapshot.c — Linda-style control snapshot model (from-scratch
 * rebuild after https://github.com/getlinda/linda's wine/bridge).
 *
 * Role and state naming follows NVDA controlTypes, ported verbatim from
 * Linda's wine/bridge/msaa_ia2.c (map_msaa_role, map_msaa_states) and
 * extended with the UIA ControlTypeId table of Linda's
 * wine/browse/browse_uia_defs.h role_map. The screen-reader side gets
 * finished names and never decodes MSAA bitmasks itself.
 */

#include "bridge_snapshot.h"

#include <stdio.h>

/* ---- Role naming: MSAA role number -> NVDA controlTypes name ---- */

const char *ctl_role_from_msaa(LONG role) {
    switch (role) {
    case 0x01: return "TITLEBAR";
    case 0x02: return "MENUBAR";
    case 0x03: return "SCROLLBAR";
    case 0x04: return "GRIP";
    case 0x05: return "SOUND";
    case 0x06: return "CURSOR";
    case 0x07: return "CARET";
    case 0x08: return "ALERT";
    case 0x09: return "WINDOW";
    case 0x0A: return "PANE";               /* ROLE_SYSTEM_CLIENT */
    case 0x0B: return "POPUPMENU";
    case 0x0C: return "MENUITEM";
    case 0x0D: return "TOOLTIP";
    case 0x0E: return "APPLICATION";
    case 0x0F: return "DOCUMENT";
    case 0x10: return "PANE";
    case 0x11: return "CHART";
    case 0x12: return "DIALOG";
    case 0x13: return "BORDER";
    case 0x14: return "GROUPING";
    case 0x15: return "SEPARATOR";
    case 0x16: return "TOOLBAR";
    case 0x17: return "STATUSBAR";
    case 0x18: return "TABLE";
    case 0x19: return "TABLECOLUMNHEADER";
    case 0x1A: return "TABLEROWHEADER";
    case 0x1B: return "TEAROFFMENU";
    case 0x1C: return "TABLECOLUMN";
    case 0x1D: return "TABLEROW";
    case 0x1E: return "TABLECELL";
    case 0x1F: return "LINK";
    case 0x20: return "HELPBALLOON";
    case 0x21: return "CHARACTER";
    case 0x22: return "LIST";
    case 0x23: return "LISTITEM";
    case 0x24: return "TREEVIEW";            /* ROLE_SYSTEM_OUTLINE */
    case 0x25: return "TREEVIEWITEM";        /* ROLE_SYSTEM_OUTLINEITEM */
    case 0x26: return "TAB";                 /* ROLE_SYSTEM_PAGETAB */
    case 0x27: return "PROPERTYPAGE";
    case 0x28: return "INDICATOR";
    case 0x29: return "GRAPHIC";
    case 0x2A: return "STATICTEXT";
    case 0x2B: return "EDITABLETEXT";        /* ROLE_SYSTEM_TEXT */
    case 0x2C: return "BUTTON";              /* ROLE_SYSTEM_PUSHBUTTON */
    case 0x2D: return "CHECKBOX";            /* ROLE_SYSTEM_CHECKBUTTON */
    case 0x2E: return "RADIOBUTTON";
    case 0x2F: return "COMBOBOX";
    case 0x30: return "DROPLIST";            /* ROLE_SYSTEM_DROPLIST */
    case 0x31: return "PROGRESSBAR";
    case 0x32: return "DIAL";
    case 0x33: return "HOTKEYFIELD";
    case 0x34: return "SLIDER";
    case 0x35: return "SPINBUTTON";
    case 0x36: return "DIAGRAM";
    case 0x37: return "ANIMATION";
    case 0x38: return "MATH";                /* ROLE_SYSTEM_EQUATION */
    case 0x39: return "DROPDOWNBUTTON";
    case 0x3A: return "MENUBUTTON";
    case 0x3B: return "DROPDOWNBUTTONGRID";
    case 0x3C: return "WHITESPACE";
    case 0x3D: return "TABCONTROL";          /* ROLE_SYSTEM_PAGETABLIST */
    case 0x3E: return "CLOCK";
    case 0x3F: return "SPLITBUTTON";
    case 0x40: return "IPADDRESS";
    case 0x41: return "TREEVIEWBUTTON";      /* ROLE_SYSTEM_OUTLINEBUTTON */
    default: break;
    }
    /* Common IAccessible2 custom roles (IA2_ROLE_*) */
    switch (role) {
    case 0x401: return "CANVAS";
    case 0x402: return "CAPTION";
    case 0x403: return "CHECKMENUITEM";
    case 0x405: return "DATEEDITOR";
    case 0x406: return "ICON";
    case 0x409: return "EMBEDDEDOBJECT";
    case 0x40D: return "FOOTER";
    case 0x40E: return "FOOTNOTE";
    case 0x40F: return "FORM";
    case 0x410: return "FRAME";
    case 0x412: return "HEADER";
    case 0x413: return "HEADING";
    case 0x416: return "LABEL";
    case 0x418: return "NOTE";
    case 0x41A: return "PAGE";
    case 0x41B: return "PARAGRAPH";
    case 0x41C: return "RADIOMENUITEM";
    case 0x421: return "SECTION";
    case 0x424: return "TEAROFFMENU";
    case 0x425: return "TERMINAL";
    case 0x427: return "TOGGLEBUTTON";
    default: break;
    }
    return "UNKNOWN";
}

/* ---- Role naming: UIA ControlTypeId -> NVDA controlTypes name ----
 * Official UIA control type IDs (uiautomationcore.h, base 50000).     */

const char *ctl_role_from_uia(int t) {
    switch (t) {
    case 50000: return "BUTTON";
    case 50001: return "CALENDAR";
    case 50002: return "CHECKBOX";
    case 50003: return "COMBOBOX";
    case 50004: return "EDITABLETEXT";       /* UIA_EditControlTypeId */
    case 50005: return "LINK";               /* UIA_HyperlinkControlTypeId */
    case 50006: return "GRAPHIC";            /* UIA_ImageControlTypeId */
    case 50007: return "LISTITEM";
    case 50008: return "LIST";
    case 50009: return "POPUPMENU";          /* UIA_MenuControlTypeId */
    case 50010: return "MENUBAR";
    case 50011: return "MENUITEM";
    case 50012: return "PROGRESSBAR";
    case 50013: return "RADIOBUTTON";
    case 50014: return "SCROLLBAR";
    case 50015: return "SLIDER";
    case 50016: return "SPINBUTTON";
    case 50017: return "STATUSBAR";
    case 50018: return "TAB";
    case 50019: return "TABCONTROL";
    case 50020: return "STATICTEXT";         /* UIA_TextControlTypeId */
    case 50021: return "TOOLBAR";
    case 50022: return "TOOLTIP";
    case 50023: return "TREEVIEW";
    case 50024: return "TREEVIEWITEM";
    case 50025: return "UNKNOWN";            /* UIA_CustomControlTypeId */
    case 50026: return "GROUPING";           /* UIA_GroupBoxControlTypeId */
    case 50027: return "THUMB";
    case 50028: return "DATAGRID";
    case 50029: return "DATAITEM";
    case 50030: return "DOCUMENT";
    case 50031: return "SPLITBUTTON";
    case 50032: return "WINDOW";
    case 50033: return "PANE";
    case 50034: return "HEADER";
    case 50035: return "HEADERITEM";
    case 50036: return "TABLE";
    case 50037: return "TITLEBAR";
    case 50038: return "SEPARATOR";
    case 50040: return "TOOLBAR";            /* UIA_AppBarControlTypeId */
    default: break;
    }
    return NULL;
}

/* ---- State naming: MSAA state bits -> NVDA controlTypes names ----
 * Official STATE_SYSTEM_* values (oleacc.h).                          */

void ctl_add_msaa_states(CtlSnapshot *snap, LONG st) {
    if (st & 0x00000001) ctl_snapshot_add_state(snap, "UNAVAILABLE");
    if (st & 0x00000002) ctl_snapshot_add_state(snap, "SELECTED");
    if (st & 0x00000004) ctl_snapshot_add_state(snap, "FOCUSED");
    if (st & 0x00000008) ctl_snapshot_add_state(snap, "PRESSED");
    if (st & 0x00000010) ctl_snapshot_add_state(snap, "CHECKED");
    if (st & 0x00000020) ctl_snapshot_add_state(snap, "HALFCHECKED");
    if (st & 0x00000040) ctl_snapshot_add_state(snap, "READONLY");
    if (st & 0x00000080) ctl_snapshot_add_state(snap, "HOTTRACKED");
    if (st & 0x00000100) ctl_snapshot_add_state(snap, "DEFAULT");
    if (st & 0x00000200) ctl_snapshot_add_state(snap, "EXPANDED");
    if (st & 0x00000400) ctl_snapshot_add_state(snap, "COLLAPSED");
    if (st & 0x00000800) ctl_snapshot_add_state(snap, "BUSY");
    if (st & 0x00002000) ctl_snapshot_add_state(snap, "MARQUEED");
    if (st & 0x00004000) ctl_snapshot_add_state(snap, "ANIMATED");
    if (st & 0x00008000) ctl_snapshot_add_state(snap, "INVISIBLE");
    if (st & 0x00010000) ctl_snapshot_add_state(snap, "OFFSCREEN");
    if (st & 0x00020000) ctl_snapshot_add_state(snap, "SIZEABLE");
    if (st & 0x00040000) ctl_snapshot_add_state(snap, "MOVEABLE");
    if (st & 0x00100000) ctl_snapshot_add_state(snap, "FOCUSABLE");
    if (st & 0x00200000) ctl_snapshot_add_state(snap, "SELECTABLE");
    if (st & 0x00400000) ctl_snapshot_add_state(snap, "LINKED");
    if (st & 0x00800000) ctl_snapshot_add_state(snap, "VISITED");
    if (st & 0x01000000) ctl_snapshot_add_state(snap, "MULTISELECTABLE");
    if (st & 0x20000000) {
        ctl_snapshot_add_state(snap, "PROTECTED");
        snap->is_password = TRUE;
    }
    if (st & 0x40000000) ctl_snapshot_add_state(snap, "HASPOPUP");
}

/* ---- Builders ---- */

void ctl_snapshot_init(CtlSnapshot *snap, HWND hwnd, LONG idObject,
                       LONG idChild, ULONG_PTR itemHandle) {
    memset(snap, 0, sizeof(*snap));
    snap->hwnd = hwnd;
    snap->idObject = idObject;
    snap->idChild = idChild;
    snap->itemHandle = itemHandle;
    if (hwnd && IsWindow(hwnd)) {
        GetClassNameW(hwnd, snap->className, 128);
        snap->className[127] = L'\0';
        GetWindowThreadProcessId(hwnd, &snap->pid);
    }
    snprintf(snap->role, SNAP_ROLE_MAX, "UNKNOWN");
}

void ctl_snapshot_add_state(CtlSnapshot *snap, const char *name) {
    if (!snap || !name || !name[0]) return;
    if (snap->state_count >= SNAP_STATE_MAX) return;
    for (int i = 0; i < snap->state_count; i++) {
        if (strcmp(snap->states[i], name) == 0) return;
    }
    snap->states[snap->state_count++] = name;
}

BOOL ctl_snapshot_has_state(const CtlSnapshot *snap, const char *name) {
    if (!snap || !name) return FALSE;
    for (int i = 0; i < snap->state_count; i++) {
        if (strcmp(snap->states[i], name) == 0) return TRUE;
    }
    return FALSE;
}

/* ---- Resolution ---- */

static void snap_set_name(CtlSnapshot *snap, const wchar_t *s) {
    if (!s || !s[0]) return;
    wcsncpy(snap->name, s, 511);
    snap->name[511] = L'\0';
    snap->has_name = TRUE;
}

static void snap_set_value(CtlSnapshot *snap, const wchar_t *s) {
    if (!s || !s[0]) return;
    wcsncpy(snap->value, s, 1023);
    snap->value[1023] = L'\0';
    snap->has_value = TRUE;
}

static void snap_set_desc(CtlSnapshot *snap, const wchar_t *s) {
    if (!s || !s[0]) return;
    wcsncpy(snap->description, s, 511);
    snap->description[511] = L'\0';
    snap->has_description = TRUE;
}

/* External pieces the resolver consumes (from wine_a11y_bridge.c /
 * bridge_uia_msaa.c / bridge_controls.c — declared in bridge.h) */
extern void strip_accel(wchar_t *s, size_t cap);

static BOOL cls_is_edit(const wchar_t *cls) {
    return _wcsicmp(cls, L"Edit") == 0 || _wcsicmp(cls, L"RichEdit20W") == 0 ||
           _wcsicmp(cls, L"RichEdit20A") == 0 || _wcsicmp(cls, L"RICHEDIT50W") == 0 ||
           _wcsicmp(cls, L"RICHEDIT50A") == 0 || _wcsicmp(cls, L"RichEdit60W") == 0;
}

void ctl_snapshot_resolve(CtlSnapshot *snap, IAccessible *ev_ia,
                          ControlProps *props) {
    HWND hwnd = snap->hwnd;
    LONG idChild = snap->idChild;
    if (!hwnd || !IsWindow(hwnd)) return;

    /* Window text (window-level nodes only; skip icon/bitmap Statics) */
    wchar_t wtext[512] = L"";
    if (idChild == CHILDID_SELF && snap->itemHandle == 0) {
        GetWindowTextW(hwnd, wtext, 512);
        if (_wcsicmp(snap->className, L"Static") == 0) {
            LONG st = GetWindowLongW(hwnd, GWL_STYLE) & SS_TYPEMASK;
            if (st == SS_ICON || st == SS_BITMAP || wtext[0] == 0xFFFF) wtext[0] = L'\0';
        }
    }

    /* MSAA pass (uses the event's IAccessible when given) */
    BSTR accName = NULL, accVal = NULL, accDesc = NULL;
    IAccessible *ia = ev_ia;
    BOOL release_ia = FALSE;
    if (!ia) {
        HRESULT hrIa = AccessibleObjectFromWindow(
            hwnd, (DWORD)(snap->idObject != 0 ? snap->idObject : OBJID_CLIENT),
            &IID_IAccessible, (void **)&ia);
        if (SUCCEEDED(hrIa) && ia) release_ia = TRUE;
        else ia = NULL;
    }
    if (ia) {
        VARIANT varChild;
        VariantInit(&varChild);
        varChild.vt = VT_I4;
        varChild.lVal = idChild;
        IAccessible_get_accName(ia, varChild, &accName);
        IAccessible_get_accValue(ia, varChild, &accVal);
        IAccessible_get_accDescription(ia, varChild, &accDesc);
        VARIANT vRole, vState;
        VariantInit(&vRole);
        VariantInit(&vState);
        if (SUCCEEDED(IAccessible_get_accRole(ia, varChild, &vRole)) &&
            (vRole.vt == VT_I4 || vRole.vt == VT_UI4)) {
            props->role = vRole.lVal;
        }
        if (SUCCEEDED(IAccessible_get_accState(ia, varChild, &vState)) &&
            (vState.vt == VT_I4 || vState.vt == VT_UI4)) {
            props->states = vState.lVal;
        }
        if (idChild == CHILDID_SELF) query_msaa_extra(ia, idChild, props);
        VariantClear(&vRole);
        VariantClear(&vState);
        VariantClear(&varChild);
        if (release_ia) IAccessible_Release(ia);
    }

    /* Win32 / CommCtrl inspection */
    inspect_win32_control(hwnd, snap->className, snap->pid, idChild,
                          snap->itemHandle, props);

    /* UIA enrichment (Linda walker parity: unconditional) */
    BSTR uiaName = NULL, uiaVal = NULL, uiaDesc = NULL;
    if (g_uia) {
        enrich_uia_control(hwnd, idChild, props, &uiaName, &uiaVal, &uiaDesc);
    }

    /* Edit caret + text (the Edit value IS its text) */
    wchar_t *editText = NULL;
    if (idChild == CHILDID_SELF && snap->itemHandle == 0 && cls_is_edit(snap->className)) {
        editText = read_edit_text(hwnd, &snap->caret_start, &snap->caret_end);
        snap->has_caret = TRUE;
    }

    /* --- Role decision (Linda order: Win32 override > MSAA > UIA) --- */
    snprintf(snap->role, SNAP_ROLE_MAX, "%s", ctl_role_from_msaa(props->role));
    if (props->uiaType > 0) {
        const char *uia_role = ctl_role_from_uia(props->uiaType);
        /* UIA refines generic MSAA roles only; never overwrite a
         * Win32-specific override (slider/progress/spin already named). */
        if (uia_role && strcmp(snap->role, "UNKNOWN") == 0) {
            snprintf(snap->role, SNAP_ROLE_MAX, "%s", uia_role);
        }
    }
    /* Password edits are PasswordEdit, never plain Edit (Linda parity) */
    if (snap->is_password &&
        (strcmp(snap->role, "EDITABLETEXT") == 0 || strcmp(snap->role, "STATICTEXT") == 0)) {
        snprintf(snap->role, SNAP_ROLE_MAX, "PASSWORDEDIT");
    }
    /* Child identifiers of list-like containers are items (Linda overlay) */
    if ((strcmp(snap->role, "WINDOW") == 0 || strcmp(snap->role, "PANE") == 0 ||
         strcmp(snap->role, "UNKNOWN") == 0) &&
        (idChild > 0 || snap->itemHandle != 0)) {
        const wchar_t *c = snap->className;
        if (_wcsicmp(c, L"SysListView32") == 0 || _wcsicmp(c, L"ListBox") == 0 ||
            _wcsicmp(c, L"ComboLBox") == 0) {
            snprintf(snap->role, SNAP_ROLE_MAX, "LISTITEM");
        } else if (_wcsicmp(c, L"SysTreeView32") == 0) {
            snprintf(snap->role, SNAP_ROLE_MAX, "TREEVIEWITEM");
        } else if (_wcsicmp(c, L"SysTabControl32") == 0) {
            snprintf(snap->role, SNAP_ROLE_MAX, "TAB");
        } else if (_wcsicmp(c, L"ToolbarWindow32") == 0) {
            snprintf(snap->role, SNAP_ROLE_MAX, "BUTTON");
        } else if (_wcsicmp(c, L"SysHeader32") == 0) {
            snprintf(snap->role, SNAP_ROLE_MAX, "TABLECOLUMNHEADER");
        }
    }

    /* --- States --- */
    ctl_add_msaa_states(snap, props->states);

    /* --- Properties --- */
    {
        /* Linda parity: the accelerator ampersand never reaches speech.
         * "Enable &sound" is announced "Enable sound". */
        const wchar_t *raw_name = props->haveName ? props->name
                                : (accName && accName[0] ? accName
                                : (uiaName && uiaName[0] ? uiaName
                                : (wtext[0] && wtext[0] != 0xFFFF ? wtext : NULL)));
        if (raw_name) {
            wchar_t clean[512];
            wcsncpy(clean, raw_name, 511);
            clean[511] = L'\0';
            strip_accel(clean, 512);
            snap_set_name(snap, clean);
        }
    }

    if (editText && editText[0]) snap_set_value(snap, editText);
    else if (props->haveVal) snap_set_value(snap, props->value);
    else if (accVal && accVal[0]) snap_set_value(snap, accVal);
    else if (uiaVal && uiaVal[0]) snap_set_value(snap, uiaVal);

    if (accDesc && accDesc[0]) snap_set_desc(snap, accDesc);
    else if (uiaDesc && uiaDesc[0]) snap_set_desc(snap, uiaDesc);
    else if (idChild == CHILDID_SELF &&
             _wcsicmp(snap->className, L"#32770") == 0) {
        /* Dialog without an accessible description: join its Static labels
         * (the notepad-style description Orca expects) */
        wchar_t dlg[512] = L"";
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
                            strip_accel(stxt, 256);
                            if (stxt[0]) {
                                if (dlg[0]) append_wbuf(dlg, 512, L" ");
                                append_wbuf(dlg, 512, stxt);
                            }
                        }
                    }
                }
            }
            ch = GetWindow(ch, GW_HWNDNEXT);
        }
        snap_set_desc(snap, dlg);
    }

    if (props->shortcut[0]) {
        wcsncpy(snap->shortcut, props->shortcut, 127);
        snap->shortcut[127] = L'\0';
        snap->has_shortcut = TRUE;
    }

    /* --- Location --- */
    RECT rc;
    if (props->haveRect) rc = props->itemRect;
    else GetWindowRect(hwnd, &rc);
    snap->left = rc.left;
    snap->top = rc.top;
    snap->width = rc.right - rc.left;
    snap->height = rc.bottom - rc.top;
    snap->has_location = TRUE;

    /* --- Position in set / level --- */
    if (props->posIdx > 0) {
        snap->pos_in_set = props->posIdx;
        snap->has_pos_in_set = TRUE;
    }
    if (props->posTotal > 0) {
        snap->size_in_set = props->posTotal;
        snap->has_size_in_set = TRUE;
    }
    if (props->posLevel > 0) {
        snap->level = props->posLevel;
        snap->has_level = TRUE;
    }

    /* --- Table coordinates --- */
    if (props->row > 0) { snap->row = props->row; snap->has_row = TRUE; }
    if (props->col > 0) { snap->col = props->col; snap->has_col = TRUE; }
    if (props->rowSpan > 1) { snap->row_span = props->rowSpan; snap->has_row_span = TRUE; }
    if (props->colSpan > 1) { snap->col_span = props->colSpan; snap->has_col_span = TRUE; }

    /* --- Child count --- */
    if (idChild == CHILDID_SELF && snap->itemHandle == 0) {
        int n = 0;
        HWND ch = GetWindow(hwnd, GW_CHILD);
        while (ch) { n++; ch = GetWindow(ch, GW_HWNDNEXT); }
        snap->child_count = n;
    }

    /* --- Owning dialog (NVDA focus-chain context) --- */
    if (idChild == CHILDID_SELF) {
        HWND up = hwnd, found = NULL;
        for (int i = 0; i < 8 && up; i++) {
            up = GetAncestor(up, GA_PARENT);
            if (!up) break;
            wchar_t ucls[64] = L"";
            GetClassNameW(up, ucls, 64);
            if (_wcsicmp(ucls, L"#32770") == 0) { found = up; break; }
        }
        if (found) {
            wchar_t t[SNAP_DIALOG_MAX] = L"";
            GetWindowTextW(found, t, SNAP_DIALOG_MAX);
            if (t[0] && t[0] != 0xFFFF) {
                strip_accel(t, SNAP_DIALOG_MAX);
                if (t[0]) {
                    wcsncpy(snap->dialog, t, SNAP_DIALOG_MAX - 1);
                    snap->has_dialog = TRUE;
                }
            }
        }
    }

    /* --- Cleanup --- */
    if (editText) free(editText);
    if (accName) SysFreeString(accName);
    if (accVal) SysFreeString(accVal);
    if (accDesc) SysFreeString(accDesc);
    if (uiaName) SysFreeString(uiaName);
    if (uiaVal) SysFreeString(uiaVal);
    if (uiaDesc) SysFreeString(uiaDesc);
}

/* ---- Serialization ---- */

void ctl_snapshot_to_json(const CtlSnapshot *snap, char **buf, size_t *cap,
                          size_t *len) {
    char tmp[256];

    snprintf(tmp, sizeof(tmp),
             "{\"hwnd\":\"0x%llx\",\"pid\":%lu,\"idObject\":%ld,\"idChild\":%ld,"
             "\"itemHandle\":\"0x%llx\",\"className\":",
             (unsigned long long)(ULONG_PTR)snap->hwnd,
             (unsigned long)snap->pid,
             (long)snap->idObject, (long)snap->idChild,
             (unsigned long long)snap->itemHandle);
    append_str(buf, cap, len, tmp);
    append_json_wstr(buf, cap, len, snap->className);

    /* Linda: role and states are finished names */
    snprintf(tmp, sizeof(tmp), ",\"role\":\"%s\",\"states\":[", snap->role);
    append_str(buf, cap, len, tmp);
    for (int i = 0; i < snap->state_count; i++) {
        if (i) append_str(buf, cap, len, ",");
        append_str(buf, cap, len, "\"");
        append_str(buf, cap, len, snap->states[i]);
        append_str(buf, cap, len, "\"");
    }
    append_str(buf, cap, len, "]");

    append_str(buf, cap, len, ",\"name\":");
    if (snap->has_name) append_json_wstr(buf, cap, len, snap->name);
    else append_str(buf, cap, len, "null");

    append_str(buf, cap, len, ",\"value\":");
    if (snap->has_value) append_json_wstr(buf, cap, len, snap->value);
    else append_str(buf, cap, len, "null");

    append_str(buf, cap, len, ",\"description\":");
    if (snap->has_description) append_json_wstr(buf, cap, len, snap->description);
    else append_str(buf, cap, len, "null");

    append_str(buf, cap, len, ",\"shortcut\":");
    if (snap->has_shortcut) append_json_wstr(buf, cap, len, snap->shortcut);
    else append_str(buf, cap, len, "null");

    if (snap->has_location) {
        snprintf(tmp, sizeof(tmp), ",\"location\":[%ld,%ld,%ld,%ld]",
                 snap->left, snap->top, snap->width, snap->height);
        append_str(buf, cap, len, tmp);
    }
    if (snap->has_level) {
        snprintf(tmp, sizeof(tmp), ",\"level\":%ld", snap->level);
        append_str(buf, cap, len, tmp);
    }
    if (snap->has_pos_in_set) {
        snprintf(tmp, sizeof(tmp), ",\"posInSet\":%ld", snap->pos_in_set);
        append_str(buf, cap, len, tmp);
    }
    if (snap->has_size_in_set) {
        snprintf(tmp, sizeof(tmp), ",\"setSize\":%ld", snap->size_in_set);
        append_str(buf, cap, len, tmp);
    }

    if (snap->has_row || snap->has_col) {
        append_str(buf, cap, len, ",\"table\":{");
        BOOL first = TRUE;
        if (snap->has_row) {
            snprintf(tmp, sizeof(tmp), "%s\"row\":%ld", first ? "" : ",", snap->row);
            append_str(buf, cap, len, tmp); first = FALSE;
        }
        if (snap->has_col) {
            snprintf(tmp, sizeof(tmp), "%s\"col\":%ld", first ? "" : ",", snap->col);
            append_str(buf, cap, len, tmp); first = FALSE;
        }
        if (snap->has_row_span) {
            snprintf(tmp, sizeof(tmp), "%s\"rowSpan\":%ld", first ? "" : ",", snap->row_span);
            append_str(buf, cap, len, tmp); first = FALSE;
        }
        if (snap->has_col_span) {
            snprintf(tmp, sizeof(tmp), "%s\"colSpan\":%ld", first ? "" : ",", snap->col_span);
            append_str(buf, cap, len, tmp); first = FALSE;
        }
        if (snap->has_row_count) {
            snprintf(tmp, sizeof(tmp), "%s\"rowCount\":%ld", first ? "" : ",", snap->row_count);
            append_str(buf, cap, len, tmp); first = FALSE;
        }
        if (snap->has_col_count) {
            snprintf(tmp, sizeof(tmp), "%s\"colCount\":%ld", first ? "" : ",", snap->col_count);
            append_str(buf, cap, len, tmp); first = FALSE;
        }
        if (snap->has_row_header) {
            append_str(buf, cap, len, first ? "" : ",");
            append_str(buf, cap, len, "\"rowHeader\":");
            append_json_wstr(buf, cap, len, snap->row_header);
            first = FALSE;
        }
        if (snap->has_col_header) {
            append_str(buf, cap, len, first ? "" : ",");
            append_str(buf, cap, len, "\"colHeader\":");
            append_json_wstr(buf, cap, len, snap->col_header);
            first = FALSE;
        }
        append_str(buf, cap, len, "}");
    }

    snprintf(tmp, sizeof(tmp), ",\"isPassword\":%s,\"childCount\":%d",
             snap->is_password ? "true" : "false", snap->child_count);
    append_str(buf, cap, len, tmp);

    if (snap->has_caret) {
        snprintf(tmp, sizeof(tmp), ",\"caret\":[%lu,%lu]",
                 (unsigned long)snap->caret_start, (unsigned long)snap->caret_end);
        append_str(buf, cap, len, tmp);
    }
    if (snap->has_dialog) {
        append_str(buf, cap, len, ",\"dialog\":");
        append_json_wstr(buf, cap, len, snap->dialog);
    }
    if (snap->has_action) {
        append_str(buf, cap, len, ",\"action\":");
        append_str(buf, cap, len, "\"");
        append_str(buf, cap, len, snap->action);
        append_str(buf, cap, len, "\"");
    }
    append_str(buf, cap, len, "}");
}
