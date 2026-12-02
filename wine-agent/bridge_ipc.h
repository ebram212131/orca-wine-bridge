/* bridge_ipc.h — IPC contract shared by every piece that lives inside a Wine
 * process: the bridge agent itself, the in-process hook DLL, and the UIA
 * proxy. Both sides include this header so the shared-memory ring layouts,
 * the message-window class and the event kinds can never drift apart.
 *
 * Speech handed over through the control ring reaches Orca as
 * "controllerSpeak" events; the ring is a fixed-slot array where writers
 * claim a slot with InterlockedIncrement, fill it, then PostMessageW the
 * bridge's message-only window (never a blocking call, so a hung UI never
 * stalls the writer). */

#ifndef WINE_BRIDGE_IPC_H
#define WINE_BRIDGE_IPC_H

/* Message-only window the agent owns; helpers find it under HWND_MESSAGE. */
#define BRIDGE_WND_CLASS  L"WineA11yBridgeMsgWnd"
#define RING_NAME         L"Local\\WineA11yRing"
#define CTRL_RING_NAME    L"Local\\WineA11yCtrlRing"

#define WM_HOOK_EVENT     (WM_USER + 200)
#define WM_CTRL_EVENT     (WM_USER + 201)

#define RING_SLOTS        64
#define CTRL_RING_SLOTS   16
#define CTRL_TEXT_CHARS   2048

/* Hook ring kinds (written by wine-a11y-hook.dll). */
#define EVT_MENU_SELECT   1
#define EVT_MENU_CLOSE    2
#define EVT_TYPED_CHAR    3
#define EVT_NAV_HINT      4

/* Control ring kinds (NVDA Controller RPC, UIA proxy). */
#define CTRL_SPEAK_TEXT    1
#define CTRL_CANCEL_SPEECH 2
#define CTRL_BRAILLE_MSG   3

#pragma pack(push, 8)
typedef struct {
    DWORD kind;
    DWORD pid;
    ULONGLONG hwnd_val;
    UINT item;
    UINT flags;
    wchar_t text[256];
} HookRingSlot;

typedef struct {
    volatile LONG write_idx;
    DWORD pad0;
    HookRingSlot slots[RING_SLOTS];
} HookRingBuffer;
#pragma pack(pop)

typedef struct {
    DWORD kind;
    DWORD pid;
    wchar_t text[CTRL_TEXT_CHARS];
} CtrlRingSlot;

typedef struct {
    volatile LONG write_idx;
    CtrlRingSlot slots[CTRL_RING_SLOTS];
} CtrlRingBuffer;

#endif /* WINE_BRIDGE_IPC_H */
