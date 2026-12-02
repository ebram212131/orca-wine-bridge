/*
 * bridge_nvda_rpc.c — Official NVDA Controller ncalrpc RPC server.
 */

#include "bridge.h"

static void push_ctrl_from_rpc(DWORD kind, const wchar_t *text) {
    if (!g_ctrl_ring || !g_msg_wnd) return;
    LONG idx = (InterlockedIncrement(&g_ctrl_ring->write_idx) - 1) & (CTRL_RING_SLOTS - 1);
    g_ctrl_ring->slots[idx].kind = kind;
    g_ctrl_ring->slots[idx].pid = 0;
    if (text) {
        wcsncpy(g_ctrl_ring->slots[idx].text, text, CTRL_TEXT_CHARS - 1);
        g_ctrl_ring->slots[idx].text[CTRL_TEXT_CHARS - 1] = L'\0';
    } else {
        g_ctrl_ring->slots[idx].text[0] = L'\0';
    }
    MemoryBarrier();
    PostMessageW(g_msg_wnd, WM_CTRL_EVENT, (WPARAM)idx, 0);
}

static BOOL read_ndr_wstr(PRPC_MESSAGE msg, wchar_t *out, size_t outChars) {
    out[0] = L'\0';
    if (!msg->Buffer || msg->BufferLength < 12) return FALSE;
    const unsigned char *p = (const unsigned char *)msg->Buffer;
    DWORD actualCount = *(const DWORD *)(p + 8);
    if (actualCount == 0 || (size_t)msg->BufferLength < 12 + (size_t)actualCount * 2) return FALSE;
    const wchar_t *src = (const wchar_t *)(p + 12);
    size_t maxScan = (actualCount < outChars - 1) ? actualCount : (outChars - 1);
    size_t copyChars = 0;
    while (copyChars < maxScan && src[copyChars] != L'\0') {
        copyChars++;
    }
    wmemcpy(out, src, copyChars);
    out[copyChars] = L'\0';
    return TRUE;
}

static void reply_rpc_u32(PRPC_MESSAGE msg, DWORD val) {
    msg->BufferLength = sizeof(DWORD);
    if (I_RpcGetBuffer(msg) == RPC_S_OK && msg->Buffer) {
        *(DWORD *)msg->Buffer = val;
    }
}

static void __RPC_API nvda_ctrl1_dispatch(PRPC_MESSAGE msg) {
    wchar_t buf[CTRL_TEXT_CHARS];
    switch (msg->ProcNum) {
        case 0: /* testIfRunning */
            reply_rpc_u32(msg, 0);
            break;
        case 1: /* speakText */
            if (read_ndr_wstr(msg, buf, CTRL_TEXT_CHARS) && buf[0]) {
                push_ctrl_from_rpc(CTRL_SPEAK_TEXT, buf);
            }
            reply_rpc_u32(msg, 0);
            break;
        case 2: /* cancelSpeech */
            push_ctrl_from_rpc(CTRL_CANCEL_SPEECH, NULL);
            reply_rpc_u32(msg, 0);
            break;
        case 3: /* brailleMessage */
            if (read_ndr_wstr(msg, buf, CTRL_TEXT_CHARS) && buf[0]) {
                push_ctrl_from_rpc(CTRL_BRAILLE_MSG, buf);
            }
            reply_rpc_u32(msg, 0);
            break;
        default:
            reply_rpc_u32(msg, 0);
            break;
    }
}

static void __RPC_API nvda_ctrl2_dispatch(PRPC_MESSAGE msg) {
    wchar_t buf[CTRL_TEXT_CHARS];
    if (msg->ProcNum == 0) { /* getProcessId([out] ulong *pid) */
        msg->BufferLength = 8;
        if (I_RpcGetBuffer(msg) == RPC_S_OK && msg->Buffer) {
            DWORD *out = (DWORD *)msg->Buffer;
            out[0] = GetCurrentProcessId();
            out[1] = 0;
        }
        return;
    }
    if (msg->ProcNum == 1) { /* speakSsml */
        if (read_ndr_wstr(msg, buf, CTRL_TEXT_CHARS) && buf[0]) {
            wchar_t plain[CTRL_TEXT_CHARS];
            size_t j = 0;
            int in_tag = 0;
            for (size_t i = 0; buf[i] && j + 1 < CTRL_TEXT_CHARS; i++) {
                if (buf[i] == L'<') { in_tag = 1; continue; }
                if (buf[i] == L'>') {
                    in_tag = 0;
                    if (j > 0 && plain[j - 1] != L' ') plain[j++] = L' ';
                    continue;
                }
                if (!in_tag) plain[j++] = buf[i];
            }
            plain[j] = L'\0';
            if (plain[0]) push_ctrl_from_rpc(CTRL_SPEAK_TEXT, plain);
        }
    }
    reply_rpc_u32(msg, 0);
}

static void __RPC_API nvda_ctrl3_dispatch(PRPC_MESSAGE msg) {
    if (msg->ProcNum == 0) { /* isSpeaking([out] boolean *speaking) */
        msg->BufferLength = 8;
        if (I_RpcGetBuffer(msg) == RPC_S_OK && msg->Buffer) {
            DWORD *out = (DWORD *)msg->Buffer;
            out[0] = 0;
            out[1] = 0;
        }
        return;
    }
    reply_rpc_u32(msg, 0);
}

static RPC_DISPATCH_FUNCTION g_ctrl1_procs[] = {
    nvda_ctrl1_dispatch, nvda_ctrl1_dispatch, nvda_ctrl1_dispatch, nvda_ctrl1_dispatch
};
static RPC_DISPATCH_TABLE g_ctrl1_table = { 4, g_ctrl1_procs, 0 };

static RPC_DISPATCH_FUNCTION g_ctrl2_procs[] = {
    nvda_ctrl2_dispatch, nvda_ctrl2_dispatch
};
static RPC_DISPATCH_TABLE g_ctrl2_table = { 2, g_ctrl2_procs, 0 };

static RPC_DISPATCH_FUNCTION g_ctrl3_procs[] = {
    nvda_ctrl3_dispatch
};
static RPC_DISPATCH_TABLE g_ctrl3_table = { 1, g_ctrl3_procs, 0 };

static RPC_SERVER_INTERFACE g_ctrl1_iface = {
    sizeof(RPC_SERVER_INTERFACE),
    { { 0xDFF50B99, 0xF7FD, 0x4CA7, { 0xA8, 0x2C, 0xDA, 0xEB, 0x3E, 0x02, 0x52, 0x95 } }, { 1, 0 } },
    { { 0x8A885D04, 0x1CEB, 0x11C9, { 0x9F, 0xE8, 0x08, 0x00, 0x2B, 0x10, 0x48, 0x60 } }, { 2, 0 } },
    &g_ctrl1_table, 0, NULL, NULL, NULL, 0
};

static RPC_SERVER_INTERFACE g_ctrl2_iface = {
    sizeof(RPC_SERVER_INTERFACE),
    { { 0x3D168D45, 0xCB58, 0x4270, { 0x82, 0x57, 0x4E, 0x0B, 0xE5, 0x15, 0xD5, 0x57 } }, { 1, 0 } },
    { { 0x8A885D04, 0x1CEB, 0x11C9, { 0x9F, 0xE8, 0x08, 0x00, 0x2B, 0x10, 0x48, 0x60 } }, { 2, 0 } },
    &g_ctrl2_table, 0, NULL, NULL, NULL, 0
};

static RPC_SERVER_INTERFACE g_ctrl3_iface = {
    sizeof(RPC_SERVER_INTERFACE),
    { { 0x019E4216, 0xA9A1, 0x7540, { 0xA2, 0x17, 0xE1, 0xA2, 0xD2, 0x79, 0x30, 0x25 } }, { 1, 0 } },
    { { 0x8A885D04, 0x1CEB, 0x11C9, { 0x9F, 0xE8, 0x08, 0x00, 0x2B, 0x10, 0x48, 0x60 } }, { 2, 0 } },
    &g_ctrl3_table, 0, NULL, NULL, NULL, 0
};

static BOOL g_rpc_listening = FALSE;

void start_nvda_rpc_server(void) {
    /* Clients derive the endpoint from their own session and desktop, the
     * way nvdaControllerClient and NVDA itself do. Listen on the current
     * desktop's name, on "Default" for clients that assume the default
     * desktop, and on the bare name older clients used — the same three
     * endpoints the BlindGameTalk stand-in serves. */
    DWORD sessionId = 0;
    ProcessIdToSessionId(GetCurrentProcessId(), &sessionId);
    HANDLE hDesk = GetThreadDesktop(GetCurrentThreadId());
    wchar_t deskName[32] = L"Default";
    GetUserObjectInformationW(hDesk, UOI_NAME, deskName, sizeof(deskName), NULL);
    wchar_t eps[3][96];
    swprintf(eps[0], 96, L"NvdaCtlr.%lu.%ls", (unsigned long)sessionId, deskName);
    swprintf(eps[1], 96, L"NvdaCtlr.%lu.Default", (unsigned long)sessionId);
    swprintf(eps[2], 96, L"NvdaCtlr");

    BOOL any = FALSE;
    for (int i = 0; i < 3; i++) {
        RPC_STATUS st = RpcServerUseProtseqEpW((RPC_WSTR)L"ncalrpc",
                                               RPC_C_LISTEN_MAX_CALLS_DEFAULT,
                                               (RPC_WSTR)eps[i], NULL);
        if (st == RPC_S_OK || st == RPC_S_DUPLICATE_ENDPOINT) any = TRUE;
    }
    if (any) {
        RpcServerRegisterIf2(&g_ctrl1_iface, NULL, NULL, RPC_IF_ALLOW_LOCAL_ONLY,
                             RPC_C_LISTEN_MAX_CALLS_DEFAULT, (unsigned)-1, NULL);
        RpcServerRegisterIf2(&g_ctrl2_iface, NULL, NULL, RPC_IF_ALLOW_LOCAL_ONLY,
                             RPC_C_LISTEN_MAX_CALLS_DEFAULT, (unsigned)-1, NULL);
        RpcServerRegisterIf2(&g_ctrl3_iface, NULL, NULL, RPC_IF_ALLOW_LOCAL_ONLY,
                             RPC_C_LISTEN_MAX_CALLS_DEFAULT, (unsigned)-1, NULL);
        RPC_STATUS lst = RpcServerListen(1, RPC_C_LISTEN_MAX_CALLS_DEFAULT, TRUE);
        if (lst == RPC_S_OK || lst == RPC_S_ALREADY_LISTENING) {
            g_rpc_listening = TRUE;
        }
    }
}

void stop_nvda_rpc_server(void) {
    if (g_rpc_listening) {
        RpcMgmtStopServerListening(NULL);
        RpcServerUnregisterIf(&g_ctrl1_iface, NULL, FALSE);
        RpcServerUnregisterIf(&g_ctrl2_iface, NULL, FALSE);
        RpcServerUnregisterIf(&g_ctrl3_iface, NULL, FALSE);
        g_rpc_listening = FALSE;
    }
}
