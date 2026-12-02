/*
 * bridge_nvda_rpc.c — Official NVDA Controller ncalrpc RPC server.
 *
 * The interface definitions served here are NVDA's own, compiled with widl:
 * idl/nvdaController.idl is a copy of NVDA's
 * nvdaHelper/interfaces/nvdaController/nvdaController.idl (NvdaController,
 * NvdaController2, NvdaController3 — every interface every
 * nvdaControllerClient.dll from 2012 on was built from) with only the two
 * widl-incompatible NvdaController2 procedures removed ([callback]
 * onSsmlMarkReached and setOnSsmlMarkReachedCallback; both come after
 * getProcessId and speakSsml, so every procedure number a client sends is
 * unchanged), and nvdaController.h + nvdaController_s.c (64-bit) /
 * nvdaController_s_x86.c (32-bit) are widl's generated server stubs. The
 * generated stubs carry the real MIDL_SERVER_INFO / proc format strings, so
 * Wine's rpcrt4 dispatches calls the same way it does for real NVDA — the
 * hand-built RPC_SERVER_INTERFACE this file once served made Wine's rpcrt4
 * reject or mis-dispatch the very calls nvdaControllerClient uses to test
 * for NVDA (testIfRunning), which is what made programs fall back to SAPI.
 *
 * Registration mirrors the BlindGameTalk stand-in (the proven reference):
 * RPC_IF_ALLOW_CALLBACKS_WITH_NO_AUTH, since controller clients set no
 * authentication, plus RpcServerListen(..., TRUE) so the agent's message
 * loop stays in charge.
 */

#include "bridge.h"
#include "nvdaController.h"

/* mingw-w64 14 rpcndr.h #defines midl_user_allocate to MIDL_user_allocate
 * and declares it taking size_t; older mingw leaves the lowercase name for
 * the stubs to link against. `size_t` (not SIZE_T) matches the declaration
 * in both cases on both bitnesses. */
void *__RPC_USER midl_user_allocate(size_t size) {
    return malloc(size);
}

void __RPC_USER midl_user_free(void *p) {
    free(p);
}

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

/* Appends the entity named at p (just past '&') to out; returns chars consumed. */
static size_t decode_entity(const wchar_t *p, wchar_t *out, size_t *o) {
    static const struct { const wchar_t *name; wchar_t ch; } known[] = {
        {L"amp;", L'&'}, {L"lt;", L'<'}, {L"gt;", L'>'}, {L"quot;", L'"'}, {L"apos;", L'\''},
    };
    size_t i;
    if (p[0] == L'#') {
        wchar_t *end;
        unsigned long cp = p[1] == L'x' || p[1] == L'X' ? wcstoul(p + 2, &end, 16) : wcstoul(p + 1, &end, 10);
        if (*end == L';' && cp > 0 && cp < 0x110000) {
            if (cp >= 0x10000) {
                cp -= 0x10000;
                out[(*o)++] = (wchar_t)(0xD800 + (cp >> 10));
                out[(*o)++] = (wchar_t)(0xDC00 + (cp & 0x3FF));
            } else {
                out[(*o)++] = (wchar_t)cp;
            }
            return (size_t)(end - p) + 1;
        }
    }
    for (i = 0; i < sizeof(known) / sizeof(known[0]); i++) {
        size_t n = wcslen(known[i].name);
        if (wcsncmp(p, known[i].name, n) == 0) {
            out[(*o)++] = known[i].ch;
            return n;
        }
    }
    out[(*o)++] = L'&';
    return 0;
}

/* Reduces SSML to its spoken text: tags dropped, entities decoded. */
static wchar_t *ssml_to_text(const wchar_t *ssml) {
    size_t n = wcslen(ssml), o = 0;
    wchar_t *out = (wchar_t *)malloc((n + 1) * sizeof *out);
    const wchar_t *p = ssml;
    if (!out) return NULL;
    while (*p) {
        if (*p == L'<') {
            const wchar_t *end = wcschr(p, L'>');
            if (!end) break;
            /* A break or paragraph boundary should not glue words together. */
            if (o > 0 && out[o - 1] != L' ') out[o++] = L' ';
            p = end + 1;
        } else if (*p == L'&') {
            p += 1 + decode_entity(p + 1, out, &o);
        } else {
            out[o++] = *p++;
        }
    }
    out[o] = L'\0';
    return out;
}

/* ---- NVDA Controller RPC entry points (widl-generated server prototypes) --
 *
 * NVDA queues controller text behind whatever it is already saying; callers
 * wanting an interrupt call cancelSpeech first, as Tolk and Prism both do.
 * speakSsml with SPEECH_PRIORITY_NOW is the one caller-side interrupt, so it
 * cancels before speaking, exactly the way real NVDA treats that priority. */

error_status_t __stdcall nvdaController_testIfRunning(void) {
    return ERROR_SUCCESS;
}

error_status_t __stdcall nvdaController_speakText(const wchar_t *text) {
    if (text && text[0]) {
        push_ctrl_from_rpc(CTRL_SPEAK_TEXT, text);
    }
    return ERROR_SUCCESS;
}

error_status_t __stdcall nvdaController_cancelSpeech(void) {
    push_ctrl_from_rpc(CTRL_CANCEL_SPEECH, NULL);
    return ERROR_SUCCESS;
}

/* There is no braille display to show it on; succeed like NVDA with braille off. */
error_status_t __stdcall nvdaController_brailleMessage(const wchar_t *message) {
    if (message && message[0]) {
        push_ctrl_from_rpc(CTRL_BRAILLE_MSG, message);
    }
    return ERROR_SUCCESS;
}

error_status_t __stdcall nvdaController_getProcessId(ULONG *pid) {
    *pid = GetCurrentProcessId();
    return ERROR_SUCCESS;
}

error_status_t __stdcall nvdaController_speakSsml(
        const wchar_t *ssml,
        const SYMBOL_LEVEL symbolLevel,
        const SPEECH_PRIORITY priority,
        const boolean asynchronous) {
    (void)symbolLevel;
    (void)asynchronous;
    if (ssml && ssml[0]) {
        wchar_t *plain = ssml_to_text(ssml);
        if (plain) {
            if (plain[0]) {
                /* "Right now" priority interrupts, the way NVDA does it;
                 * every other priority queues behind current speech. */
                if (priority == SPEECH_PRIORITY_NOW) {
                    push_ctrl_from_rpc(CTRL_CANCEL_SPEECH, NULL);
                }
                push_ctrl_from_rpc(CTRL_SPEAK_TEXT, plain);
            }
            free(plain);
        }
    }
    return ERROR_SUCCESS;
}

/* Crosstalk semantics (shared with the reference stand-in): there are no
 * per-utterance ids to track, so callers that wait for speech end must not
 * be held hostage — report silent while connected. */
error_status_t __stdcall nvdaController_isSpeaking(boolean *speaking) {
    *speaking = FALSE;
    return ERROR_SUCCESS;
}

static BOOL g_rpc_listening = FALSE;

static BOOL listen_on(const wchar_t *endpoint) {
    RPC_STATUS st = RpcServerUseProtseqEpW((RPC_WSTR)L"ncalrpc",
                                           RPC_C_PROTSEQ_MAX_REQS_DEFAULT,
                                           (RPC_WSTR)endpoint, NULL);
    return st == RPC_S_OK || st == RPC_S_DUPLICATE_ENDPOINT;
}

void start_nvda_rpc_server(void) {
    RPC_IF_HANDLE ifs[] = {
        nvdaController_NvdaController_v1_0_s_ifspec,
        nvdaController_NvdaController2_v1_0_s_ifspec,
        nvdaController_NvdaController3_v1_0_s_ifspec,
    };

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
        any |= listen_on(eps[i]);
    }
    if (!any) return;

    for (int i = 0; i < 3; i++) {
        RPC_STATUS st = RpcServerRegisterIf2(ifs[i], NULL, NULL,
                                             RPC_IF_ALLOW_CALLBACKS_WITH_NO_AUTH,
                                             RPC_C_LISTEN_MAX_CALLS_DEFAULT,
                                             (unsigned)-1, NULL);
        if (st != RPC_S_OK) {
            fprintf(stderr, "wine-a11y-bridge: RpcServerRegisterIf2 if %d failed %lu\n",
                    i, (unsigned long)st);
            fflush(stderr);
            return;
        }
    }
    RPC_STATUS lst = RpcServerListen(1, RPC_C_LISTEN_MAX_CALLS_DEFAULT, TRUE);
    if (lst == RPC_S_OK || lst == RPC_S_ALREADY_LISTENING) {
        g_rpc_listening = TRUE;
    }
}

void stop_nvda_rpc_server(void) {
    if (g_rpc_listening) {
        RpcMgmtStopServerListening(NULL);
        RpcServerUnregisterIf(nvdaController_NvdaController_v1_0_s_ifspec, NULL, FALSE);
        RpcServerUnregisterIf(nvdaController_NvdaController2_v1_0_s_ifspec, NULL, FALSE);
        RpcServerUnregisterIf(nvdaController_NvdaController3_v1_0_s_ifspec, NULL, FALSE);
        g_rpc_listening = FALSE;
    }
}
