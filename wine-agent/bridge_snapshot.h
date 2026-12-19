/*
 * bridge_snapshot.h — Linda-style control snapshots for the wine-a11y-bridge
 * agent (rebuilt from scratch after https://github.com/getlinda/linda's
 * wine/bridge model).
 *
 * The Linda model: every accessible control is resolved into ONE complete
 * snapshot on the Wine side — role and states as NVDA controlTypes names
 * ("BUTTON", "CHECKBOX", "FOCUSED", "CHECKED", ...), plus name, value,
 * description, shortcut, location, position-in-set, table coordinates,
 * caret, password flag and the owning dialog. The screen-reader side
 * consumes the snapshot verbatim; it never decodes MSAA bitmasks itself.
 *
 * This replaces the old bitmask wire format whose role table was shifted
 * by one from 0x1C onward (push buttons announced as "check box", static
 * text as "edit field", ...).
 */

#ifndef BRIDGE_SNAPSHOT_H
#define BRIDGE_SNAPSHOT_H

#include "bridge.h"

#define SNAP_ROLE_MAX        32
#define SNAP_STATE_MAX       24
#define SNAP_STATE_NAME_MAX  24
#define SNAP_DIALOG_MAX      256
#define SNAP_ACTION_MAX      64

typedef struct {
    /* Identity */
    HWND hwnd;
    LONG idObject;
    LONG idChild;
    ULONG_PTR itemHandle;
    DWORD pid;
    wchar_t className[128];

    /* Linda-style role + states — NVDA controlTypes names, Wine-side */
    char role[SNAP_ROLE_MAX];
    const char *states[SNAP_STATE_MAX];
    int state_count;

    /* Properties */
    BOOL has_name;
    wchar_t name[512];
    BOOL has_value;
    wchar_t value[1024];
    BOOL has_description;
    wchar_t description[512];
    BOOL has_shortcut;
    wchar_t shortcut[128];

    /* Location (screen coordinates, [left, top, width, height]) */
    BOOL has_location;
    LONG left, top, width, height;

    /* Position in set (Linda parity: level / posInSet / setSize) */
    BOOL has_level;
    LONG level;
    BOOL has_pos_in_set;
    LONG pos_in_set;
    BOOL has_size_in_set;
    LONG size_in_set;

    /* Table coordinates (Linda parity: row/column/spans/counts/headers) */
    BOOL has_row, has_col, has_row_span, has_col_span;
    LONG row, col, row_span, col_span;
    BOOL has_row_count, has_col_count;
    LONG row_count, col_count;
    BOOL has_row_header, has_col_header;
    wchar_t row_header[512];
    wchar_t col_header[512];

    /* Flags */
    BOOL is_password;
    BOOL has_caret;
    DWORD caret_start, caret_end;
    int child_count;
    BOOL has_dialog;
    wchar_t dialog[SNAP_DIALOG_MAX];
    BOOL has_action;
    char action[SNAP_ACTION_MAX];
} CtlSnapshot;

/* --- Builders --- */
void ctl_snapshot_init(CtlSnapshot *snap, HWND hwnd, LONG idObject,
                       LONG idChild, ULONG_PTR itemHandle);
void ctl_snapshot_add_state(CtlSnapshot *snap, const char *name);
BOOL ctl_snapshot_has_state(const CtlSnapshot *snap, const char *name);

/* --- Role/state name mapping (ported from linda wine/bridge/msaa_ia2.c) ---
 * MSAA role number  -> NVDA controlTypes role name
 * UIA ControlTypeId -> NVDA controlTypes role name
 * MSAA state bits   -> NVDA controlTypes state names (append-only)      */
const char *ctl_role_from_msaa(LONG role);
const char *ctl_role_from_uia(int uia_control_type);
void ctl_add_msaa_states(CtlSnapshot *snap, LONG state_bits);

/* --- Resolution: MSAA + UIA + Win32 -> snapshot -----------------------
 * Reads MSAA name/role/states (unless ev_ia carries them), UIA
 * enrichment, CommCtrl inspection (inspect_win32_control) and the edit
 * caret, then names everything Linda-style into the snapshot.          */
void ctl_snapshot_resolve(CtlSnapshot *snap, IAccessible *ev_ia,
                          ControlProps *props);

/* --- Serialization ----------------------------------------------------
 * Emits the Linda-style node JSON: "role" as a string, "states" as an
 * array of strings, "location" as [left, top, width, height], plus all
 * the identity fields the extension already knows (hwnd, pid, ...).   */
void ctl_snapshot_to_json(const CtlSnapshot *snap, char **buf, size_t *cap,
                          size_t *len);

#endif /* BRIDGE_SNAPSHOT_H */
