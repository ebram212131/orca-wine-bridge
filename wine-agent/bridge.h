/*
 * bridge.h — Shared declarations for the modular wine-a11y-bridge agent.
 */

#ifndef WINE_A11Y_BRIDGE_H
#define WINE_A11Y_BRIDGE_H

#define COBJMACROS
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <commctrl.h>
#include <ole2.h>
#include <oleacc.h>
#include <rpc.h>
#include <rpcdcep.h>
#include <uiautomation.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <wchar.h>

#ifndef BRIDGE_VERSION
#define BRIDGE_VERSION "dev"
#endif

#define WM_CLIENT_CMD     (WM_USER + 101)
#define TIMER_NAV_CHECK   1
#define TIMER_NAV_POLL    2

/* IPC contract shared with the in-process helpers (hook DLL, UIA proxy).
 * BRIDGE_WND_CLASS, the ring names and BRIDGE_MUTEX_NAME are per-bitness
 * (see bridge_ipc.h) so the 64-bit and 32-bit agents never collide. */
#include "bridge_ipc.h"

#ifndef STATE_SYSTEM_SELECTED
#define STATE_SYSTEM_SELECTED     0x00000002
#endif
#ifndef STATE_SYSTEM_UNAVAILABLE
#define STATE_SYSTEM_UNAVAILABLE  0x00000001
#endif
#ifndef STATE_SYSTEM_PROTECTED
#define STATE_SYSTEM_PROTECTED    0x20000000
#endif
#ifndef STATE_SYSTEM_HASPOPUP
#define STATE_SYSTEM_HASPOPUP     0x40000000
#endif
#ifndef ROLE_SYSTEM_MENUPOPUP
#define ROLE_SYSTEM_MENUPOPUP     0x0b
#endif
#ifndef ROLE_SYSTEM_MENUITEM
#define ROLE_SYSTEM_MENUITEM      0x0c
#endif
#ifndef STATE_SYSTEM_FOCUSED
#define STATE_SYSTEM_FOCUSED      0x00000004
#endif
#ifndef STATE_SYSTEM_CHECKED
#define STATE_SYSTEM_CHECKED      0x00000010
#endif
#ifndef STATE_SYSTEM_MIXED
#define STATE_SYSTEM_MIXED        0x00000020
#endif
#ifndef STATE_SYSTEM_EXPANDED
#define STATE_SYSTEM_EXPANDED     0x00000200
#endif
#ifndef STATE_SYSTEM_COLLAPSED
#define STATE_SYSTEM_COLLAPSED    0x00000400
#endif
#ifndef STATE_SYSTEM_FOCUSABLE
#define STATE_SYSTEM_FOCUSABLE    0x00100000
#endif
#ifndef ROLE_SYSTEM_SCROLLBAR
#define ROLE_SYSTEM_SCROLLBAR     0x03
#endif
#ifndef ROLE_SYSTEM_TOOLTIP
#define ROLE_SYSTEM_TOOLTIP       0x0D
#endif
#ifndef ROLE_SYSTEM_TOOLBAR
#define ROLE_SYSTEM_TOOLBAR       0x16
#endif
#ifndef ROLE_SYSTEM_COLUMNHEADER
#define ROLE_SYSTEM_COLUMNHEADER  0x19
#endif
#ifndef ROLE_SYSTEM_SEPARATOR
#define ROLE_SYSTEM_SEPARATOR     0x15
#endif

/* --- 32-bit (WoW64) CommCtrl struct layouts for cross-process queries --- */
#pragma pack(push, 4)
typedef struct {
    UINT mask;
    int iItem;
    int iSubItem;
    UINT state;
    UINT stateMask;
    DWORD pszText;
    int cchTextMax;
    int iImage;
    DWORD lParam;
    int iIndent;
    int iGroupId;
    UINT cColumns;
    DWORD puColumns;
    DWORD piColFmt;
    int iGroup;
} LVITEMW_32;

typedef struct {
    UINT mask;
    DWORD hItem;
    UINT state;
    UINT stateMask;
    DWORD pszText;
    int cchTextMax;
    int iImage;
    int iSelectedImage;
    int cChildren;
    DWORD lParam;
} TVITEMW_32;

typedef struct {
    UINT mask;
    DWORD dwState;
    DWORD dwStateMask;
    DWORD pszText;
    int cchTextMax;
    int iImage;
    DWORD lParam;
} TCITEMW_32;

typedef struct {
    UINT mask;
    int cxy;
    DWORD pszText;
    DWORD hbm;
    int cchTextMax;
    int fmt;
    DWORD lParam;
    int iImage;
    int iOrder;
    UINT type;
    DWORD pvFilter;
    UINT state;
} HDITEMW_32;

typedef struct {
    int iBitmap;
    int idCommand;
    BYTE fsState;
    BYTE fsStyle;
    BYTE bReserved[2];
    DWORD dwData;
    DWORD iString;
} TBBUTTON_32;
#pragma pack(pop)

typedef struct {
    HWND hwnd;
    LONG idChild;
    ULONG_PTR itemHandle;
    LONG role;
    LONG states;
    DWORD selStart;
    DWORD selEnd;
    wchar_t name[512];
    wchar_t value[512];
} ReportedNode;

typedef struct {
    HANDLE hProc;
    DWORD pid;
    BOOL isWow64;
    void *remoteBuf;
    size_t remoteSize;
    DWORD lastUsedTick;
} RemoteMem;

#define RMEM_TEXT_OFF   256
#define RMEM_TEXT_CHARS 512

typedef struct {
    wchar_t name[512];
    wchar_t value[1024];
    wchar_t shortcut[128];
    BOOL haveName;
    BOOL haveVal;
    BOOL haveRect;
    RECT itemRect;
    LONG role;
    LONG states;
    int uiaType;
    int posIdx;
    int posTotal;
    int posLevel;
    int row;
    int col;
    int rowSpan;
    int colSpan;
} ControlProps;

/* Global state (defined in wine_a11y_bridge.c) */
extern CtrlRingBuffer *g_ctrl_ring;
extern HWND g_msg_wnd;
extern IUIAutomation *g_uia;

/* JSON & string helpers (wine_a11y_bridge.c) */
BOOL append_str(char **buf, size_t *cap, size_t *len, const char *s);
void append_json_wstr(char **buf, size_t *cap, size_t *len, const wchar_t *ws);
void append_wbuf(wchar_t *dst, size_t dstChars, const wchar_t *src);
void strip_accel(wchar_t *text, size_t cap);
void serialize_node_full(HWND hwnd, LONG idObject, LONG idChild,
                         ULONG_PTR itemHandle, IAccessible *ev_ia,
                         char **buf, size_t *cap, size_t *len,
                         ReportedNode *outInfo);
void serialize_node(HWND hwnd, LONG idObject, LONG idChild,
                    char **buf, size_t *cap, size_t *len);

/* Remote memory cache (bridge_controls.c) */
RemoteMem *rmem_get(DWORD pid);
void rmem_cleanup_all(void);

/* Win32 / CommCtrl control inspection & actions (bridge_controls.c) */
wchar_t *read_edit_text(HWND hwnd, DWORD *sel_start, DWORD *sel_end);
BOOL inspect_win32_control(HWND hwnd, const wchar_t *cls, DWORD pid,
                           LONG idChild, ULONG_PTR itemHandle,
                           ControlProps *props);
BOOL enum_win32_control_children(HWND hwnd, const wchar_t *cls,
                                 char **buf, size_t *cap, size_t *len,
                                 int *first);
BOOL do_win32_control_action(HWND hwnd, const wchar_t *cls,
                             LONG idChild, ULONG_PTR itemHandle);
BOOL set_win32_control_value(HWND hwnd, const wchar_t *cls, const wchar_t *val);

/* UIA & MSAA protocol support (bridge_uia_msaa.c) */
void enrich_uia_control(HWND hwnd, LONG idChild, ControlProps *props,
                        BSTR *uiaName, BSTR *uiaVal, BSTR *uiaDesc);
BOOL enum_uia_children(HWND hwnd, char **buf, size_t *cap, size_t *len, int *first);
BOOL do_uia_action(HWND hwnd, LONG idChild);
BOOL set_uia_value(HWND hwnd, LONG idChild, const wchar_t *val);
void query_msaa_extra(IAccessible *ia, LONG idChild, ControlProps *props);

/* NVDA Controller ncalrpc RPC server (bridge_nvda_rpc.c) */
void start_nvda_rpc_server(void);
void stop_nvda_rpc_server(void);

#endif /* WINE_A11Y_BRIDGE_H */
