/* bridge_ipc.h — IPC contract shared by every piece that lives inside a Wine
 * process: the bridge agents (64-bit and 32-bit/WoW64), the in-process hook
 * DLL, the UIA proxy, and the SAPI engine. Both sides include this header so
 * the shared-memory ring layouts, the message-window classes and the event
 * kinds can never drift apart.
 *
 * Every agent bitness owns a private window class, ring pair and mutex so
 * both agents can run side by side in one prefix: the 64-bit agent serves
 * 64-bit processes, the 32-bit agent serves WoW64 ones (a 64-bit process can
 * neither load a 32-bit hook DLL nor reliably read a 32-bit window's
 * controls under Wine). In-app helpers (hook DLL, UIA proxy, SAPI engine)
 * compiled 32-bit prefer the 32-bit pair and fall back to the 64-bit names,
 * and vice versa — the ring layouts below are deliberately pointer-free and
 * packed identically in both bitnesses, so a writer of one bitness can hand
 * its slot to the surviving agent of the other bitness when its own agent
 * is not running.
 *
 * Speech handed over through the control ring reaches Orca as
 * "controllerSpeak" events; the ring is a fixed-slot array where writers
 * claim a slot with InterlockedIncrement, fill it, then PostMessageW the
 * agent's message-only window (never a blocking call, so a hung UI never
 * stalls the writer). */

#ifndef WINE_BRIDGE_IPC_H
#define WINE_BRIDGE_IPC_H

#ifdef _WIN64
/* 64-bit agent: default names, kept identical to older releases. */
#define BRIDGE_WND_CLASS   L"WineA11yBridgeMsgWnd"
#define RING_NAME          L"Local\\WineA11yRing"
#define CTRL_RING_NAME     L"Local\\WineA11yCtrlRing"
#define BRIDGE_MUTEX_NAME  L"Local\\WineA11yBridgeMutex"
/* The 32-bit (WoW64) agent's names, used as a fallback when only it runs. */
#define BRIDGE_WND_CLASS_ALT   L"WineA11yBridgeMsgWnd32"
#define RING_NAME_ALT          L"Local\\WineA11yRing32"
#define CTRL_RING_NAME_ALT     L"Local\\WineA11yCtrlRing32"
#else
/* 32-bit (WoW64) agent: suffixed names so it never collides with the 64-bit
 * agent's window class, shared-memory rings or single-instance mutex. */
#define BRIDGE_WND_CLASS   L"WineA11yBridgeMsgWnd32"
#define RING_NAME          L"Local\\WineA11yRing32"
#define CTRL_RING_NAME     L"Local\\WineA11yCtrlRing32"
#define BRIDGE_MUTEX_NAME  L"Local\\WineA11yBridgeMutex32"
/* The 64-bit agent's names, used as a fallback when only it runs. */
#define BRIDGE_WND_CLASS_ALT   L"WineA11yBridgeMsgWnd"
#define RING_NAME_ALT          L"Local\\WineA11yRing"
#define CTRL_RING_NAME_ALT     L"Local\\WineA11yCtrlRing"
#endif

#define WM_HOOK_EVENT     (WM_USER + 200)
#define WM_CTRL_EVENT     (WM_USER + 201)

#define RING_SLOTS        64
#define CTRL_RING_SLOTS   16
#define CTRL_TEXT_CHARS   2048

/* Hook ring kinds (written by wine-a11y-hook[32].dll). */
#define EVT_MENU_SELECT   1
#define EVT_MENU_CLOSE    2
#define EVT_TYPED_CHAR    3
#define EVT_NAV_HINT      4

/* Control ring kinds (NVDA Controller RPC, UIA proxy, SAPI engine). */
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

/* No #pragma pack here on purpose: the largest member alignment is 4 in
 * both bitnesses, so 32-bit and 64-bit writers agree on every offset. Keep
 * it pointer-free for the same reason. */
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
