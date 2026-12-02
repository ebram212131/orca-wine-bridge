/*
 * wine_sapi_tts.c — SAPI 5 ISpTTSEngine COM DLL for Wine.
 *
 * Registers "Linda Wine SAPI5" under:
 *   HKLM\SOFTWARE\Microsoft\Speech\Voices\Tokens\LindaVoice
 *   HKLM\SOFTWARE\Classes\CLSID\{7D6E4A10-1B2C-4D3E-9F01-1234567890AB}\InprocServer32
 *
 * The same file name (wine-sapi-tts.dll) is deployed in system32 (this
 * 64-bit build) and syswow64 (the 32-bit build). Wine shares the registry
 * between bitnesses and redirects system32 paths of 32-bit processes to
 * syswow64, so one registration serves 64-bit apps directly and 32-bit
 * apps through the redirect — the WoW64 way SAPI voices work on Wine.
 * Do NOT write Wow6432Node keys from here: on Wine merely creating that
 * subkey would flip the whole 32-bit view of HKLM\Software.
 *
 * When any Windows app/game (e.g., Manamon, pyttsx3, System.Speech) calls
 * ISpVoice::GetVoices() and ISpVoice::Speak(), Wine's sapi.dll invokes our
 * ISpTTSEngine::Speak(), which forwards the text lock-free via
 * Local\WineA11yCtrlRing to wine-a11y-bridge.exe -> Linda speech.
 */

#define COBJMACROS
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <objbase.h>
#include <mmreg.h>
#include <sapi.h>
#include <wchar.h>
#include <stddef.h>
#include <stdlib.h>
#include <string.h>

/* Window class, control-ring name and event kinds come from the shared IPC
 * contract: this DLL is built in both bitnesses and prefers the agent of its
 * own bitness, falling back to the other agent when only it is running. */
#include "bridge_ipc.h"

#define SPF_PURGEBEFORESPEAK 2
#define SPF_IS_NOT_XML       4
#define SPF_ASYNC            1

/* {7D6E4A10-1B2C-4D3E-9F01-1234567890AB} */
static const GUID CLSID_LindaSpTTSEngine = {
    0x7d6e4a10, 0x1b2c, 0x4d3e, { 0x9f, 0x01, 0x12, 0x34, 0x56, 0x78, 0x90, 0xab }
};
/* {A74D7C8E-4CC5-4F2F-A6EB-804DEE18500E} */
static const GUID IID_ISpTTSEngine_local = {
    0xa74d7c8e, 0x4cc5, 0x4f2f, { 0xa6, 0xeb, 0x80, 0x4d, 0xee, 0x18, 0x50, 0x0e }
};
/* {5B559F40-E952-11D2-BB91-00C04F8EE6C0} */
static const GUID IID_ISpObjectWithToken_local = {
    0x5b559f40, 0xe952, 0x11d2, { 0xbb, 0x91, 0x00, 0xc0, 0x4f, 0x8e, 0xe6, 0xc0 }
};
/* {C31ADBAE-527F-4FF5-A230-F62BB61FF70C} SPDFID_WaveFormatEx */
static const GUID SPDFID_WaveFormatEx_local = {
    0xc31adbae, 0x527f, 0x4ff5, { 0xa2, 0x30, 0xf6, 0x2b, 0xb6, 0x1f, 0xf7, 0x0c }
};

/* Ring layouts come from bridge_ipc.h; only the writer-side pairing below
 * is SAPI-specific. */

static const wchar_t *g_ring_name = NULL;
static CtrlRingBuffer *g_ctrl_ring = NULL;
static HANDLE g_ctrl_map = NULL;
static HINSTANCE g_hinst = NULL;
static LONG g_lock_cnt = 0;

/* The agent window of this DLL's bitness first, the other bitness's agent
 * second; the ring opened afterwards follows whichever agent answered so a
 * slot index always lands in the ring that agent actually reads. */
static HWND find_bridge_wnd(void) {
    HWND bridge = FindWindowExW(HWND_MESSAGE, NULL, BRIDGE_WND_CLASS, NULL);
    if (bridge) {
        g_ring_name = CTRL_RING_NAME;
        return bridge;
    }
    bridge = FindWindowExW(HWND_MESSAGE, NULL, BRIDGE_WND_CLASS_ALT, NULL);
    if (bridge) g_ring_name = CTRL_RING_NAME_ALT;
    return bridge;
}

static CtrlRingBuffer *get_ctrl_ring(void) {
    if (g_ctrl_ring) return g_ctrl_ring;
    if (!g_ring_name) g_ring_name = CTRL_RING_NAME;
    HANDLE h = OpenFileMappingW(FILE_MAP_ALL_ACCESS, FALSE, g_ring_name);
    if (!h) return NULL;
    CtrlRingBuffer *p = (CtrlRingBuffer *)MapViewOfFile(h, FILE_MAP_ALL_ACCESS, 0, 0, sizeof(CtrlRingBuffer));
    if (!p) { CloseHandle(h); return NULL; }
    g_ctrl_map = h;
    g_ctrl_ring = p;
    return g_ctrl_ring;
}

static void send_ctrl_msg(DWORD kind, const wchar_t *text) {
    HWND bridge = find_bridge_wnd();
    if (!bridge) return;
    CtrlRingBuffer *ring = get_ctrl_ring();
    if (!ring) return;
    LONG idx = (InterlockedIncrement(&ring->write_idx) - 1) & (CTRL_RING_SLOTS - 1);
    ring->slots[idx].kind = kind;
    ring->slots[idx].pid = GetCurrentProcessId();
    if (text) {
        wcsncpy(ring->slots[idx].text, text, CTRL_TEXT_CHARS - 1);
        ring->slots[idx].text[CTRL_TEXT_CHARS - 1] = L'\0';
    } else {
        ring->slots[idx].text[0] = L'\0';
    }
    MemoryBarrier();
    PostMessageW(bridge, WM_CTRL_EVENT, (WPARAM)idx, 0);
}

/* --- SAPI5 DDK fragment & engine interfaces --- */
typedef struct tagSPVTEXTFRAG_local {
    struct tagSPVTEXTFRAG_local *pNext;
    SPVSTATE State;
    LPCWSTR pTextStart;
    ULONG ulTextLen;
    ULONG ulTextSrcOffset;
} SPVTEXTFRAG_local;

typedef struct ISpTTSEngineVtbl_local {
    HRESULT (STDMETHODCALLTYPE *QueryInterface)(void *This, REFIID riid, void **ppv);
    ULONG (STDMETHODCALLTYPE *AddRef)(void *This);
    ULONG (STDMETHODCALLTYPE *Release)(void *This);
    HRESULT (STDMETHODCALLTYPE *Speak)(
        void *This, DWORD dwSpeakFlags, REFGUID rguidFormatId,
        const WAVEFORMATEX *pWaveFormatEx, const SPVTEXTFRAG_local *pTextFragList,
        IUnknown *pOutputSite);
    HRESULT (STDMETHODCALLTYPE *GetOutputFormat)(
        void *This, const GUID *pTargetFmtId, const WAVEFORMATEX *pTargetWaveFormatEx,
        GUID *pOutputFormatId, WAVEFORMATEX **ppCoMemOutputWaveFormatEx);
} ISpTTSEngineVtbl_local;

typedef struct ISpObjectWithTokenVtbl_local {
    HRESULT (STDMETHODCALLTYPE *QueryInterface)(void *This, REFIID riid, void **ppv);
    ULONG (STDMETHODCALLTYPE *AddRef)(void *This);
    ULONG (STDMETHODCALLTYPE *Release)(void *This);
    HRESULT (STDMETHODCALLTYPE *SetObjectToken)(void *This, IUnknown *pToken);
    HRESULT (STDMETHODCALLTYPE *GetObjectToken)(void *This, IUnknown **ppToken);
} ISpObjectWithTokenVtbl_local;

typedef struct {
    const ISpTTSEngineVtbl_local *lpVtblEngine;
    const ISpObjectWithTokenVtbl_local *lpVtblToken;
    LONG ref;
    IUnknown *token;
} LindaTTS;

static HRESULT STDMETHODCALLTYPE tts_qi(void *This, REFIID riid, void **ppv) {
    LindaTTS *self = (LindaTTS *)This;
    if (!ppv) return E_POINTER;
    if (IsEqualIID(riid, &IID_IUnknown) || IsEqualIID(riid, &IID_ISpTTSEngine_local)) {
        *ppv = &self->lpVtblEngine;
        InterlockedIncrement(&self->ref);
        return S_OK;
    }
    if (IsEqualIID(riid, &IID_ISpObjectWithToken_local)) {
        *ppv = &self->lpVtblToken;
        InterlockedIncrement(&self->ref);
        return S_OK;
    }
    *ppv = NULL;
    return E_NOINTERFACE;
}

static ULONG STDMETHODCALLTYPE tts_addref(void *This) {
    LindaTTS *self = (LindaTTS *)This;
    return (ULONG)InterlockedIncrement(&self->ref);
}

static ULONG STDMETHODCALLTYPE tts_release(void *This) {
    LindaTTS *self = (LindaTTS *)This;
    ULONG r = (ULONG)InterlockedDecrement(&self->ref);
    if (r == 0) {
        if (self->token) IUnknown_Release(self->token);
        free(self);
        InterlockedDecrement(&g_lock_cnt);
    }
    return r;
}

/* SAPI parses SSML by default (SPF_IS_NOT_XML turns it off): without
 * stripping, the tags themselves would be read aloud ("left angle bracket
 * voice right angle bracket"...). Keep the text of plain-tag-free speech
 * untouched, since "<" and ">" are legitimate characters there. */
static void strip_xml_tags(const wchar_t *src, wchar_t *dst, size_t dst_chars) {
    size_t j = 0;
    int in_tag = 0;
    for (size_t i = 0; src[i] && j + 1 < dst_chars; i++) {
        if (!in_tag && src[i] == L'<') {
            in_tag = 1;
            continue;
        }
        if (in_tag) {
            if (src[i] == L'>') in_tag = 0;
            continue;
        }
        dst[j++] = src[i];
    }
    while (j > 0 && (dst[j - 1] == L' ' || dst[j - 1] == L'\r' || dst[j - 1] == L'\n')) j--;
    dst[j] = L'\0';
}

static HRESULT STDMETHODCALLTYPE tts_speak(
    void *This, DWORD dwSpeakFlags, REFGUID rguidFormatId,
    const WAVEFORMATEX *pWaveFormatEx, const SPVTEXTFRAG_local *pTextFragList,
    IUnknown *pOutputSite
) {
    (void)This; (void)rguidFormatId; (void)pWaveFormatEx; (void)pOutputSite;
    if (dwSpeakFlags & SPF_PURGEBEFORESPEAK) {
        send_ctrl_msg(CTRL_CANCEL_SPEECH, NULL);
    }
    wchar_t buf[CTRL_TEXT_CHARS];
    size_t pos = 0;
    const SPVTEXTFRAG_local *f = pTextFragList;
    while (f && pos + 1 < CTRL_TEXT_CHARS) {
        if (f->State.eAction == SPVA_Speak && f->pTextStart && f->ulTextLen > 0 &&
            f->State.Volume > 0) { /* volume 0 is a mute: the caller expects silence */
            size_t avail = CTRL_TEXT_CHARS - 1 - pos;
            size_t take = f->ulTextLen < avail ? f->ulTextLen : avail;
            wmemcpy(buf + pos, f->pTextStart, take);
            pos += take;
        }
        f = f->pNext;
    }
    buf[pos] = L'\0';
    wchar_t stripped[CTRL_TEXT_CHARS];
    const wchar_t *payload = buf;
    if (!(dwSpeakFlags & SPF_IS_NOT_XML)) {
        strip_xml_tags(buf, stripped, CTRL_TEXT_CHARS);
        payload = stripped;
    }
    if (payload[0]) {
        send_ctrl_msg(CTRL_SPEAK_TEXT, payload);
    }
    return S_OK;
}

static HRESULT STDMETHODCALLTYPE tts_get_output_format(
    void *This, const GUID *pTargetFmtId, const WAVEFORMATEX *pTargetWaveFormatEx,
    GUID *pOutputFormatId, WAVEFORMATEX **ppCoMemOutputWaveFormatEx
) {
    (void)This;
    /* Pass the caller's requested format straight through: sapi.dll then
     * skips pointless resampling of speech that never reaches the wave
     * device anyway — the bridge speaks it. Fall back to mono 22050 Hz
     * 16-bit PCM when the caller asks without a target. */
    if (pOutputFormatId) {
        if (pTargetFmtId) *pOutputFormatId = *pTargetFmtId;
        else *pOutputFormatId = SPDFID_WaveFormatEx_local;
    }
    if (ppCoMemOutputWaveFormatEx) {
        if (pTargetWaveFormatEx) {
            WAVEFORMATEX *wf = (WAVEFORMATEX *)CoTaskMemAlloc(sizeof(WAVEFORMATEX));
            if (!wf) return E_OUTOFMEMORY;
            *wf = *pTargetWaveFormatEx;
            *ppCoMemOutputWaveFormatEx = wf;
            return S_OK;
        }
        WAVEFORMATEX *wf = (WAVEFORMATEX *)CoTaskMemAlloc(sizeof(WAVEFORMATEX));
        if (!wf) return E_OUTOFMEMORY;
        memset(wf, 0, sizeof(*wf));
        wf->wFormatTag = WAVE_FORMAT_PCM;
        wf->nChannels = 1;
        wf->nSamplesPerSec = 22050;
        wf->wBitsPerSample = 16;
        wf->nBlockAlign = 2;
        wf->nAvgBytesPerSec = 44100;
        *ppCoMemOutputWaveFormatEx = wf;
    }
    return S_OK;
}

/* ISpObjectWithToken wrappers adjusting `This` from &lpVtblToken back to LindaTTS* */
static LindaTTS *from_token(void *This) {
    return (LindaTTS *)((BYTE *)This - offsetof(LindaTTS, lpVtblToken));
}
static HRESULT STDMETHODCALLTYPE tok_qi(void *This, REFIID riid, void **ppv) {
    return tts_qi(from_token(This), riid, ppv);
}
static ULONG STDMETHODCALLTYPE tok_addref(void *This) {
    return tts_addref(from_token(This));
}
static ULONG STDMETHODCALLTYPE tok_release(void *This) {
    return tts_release(from_token(This));
}
static HRESULT STDMETHODCALLTYPE tok_set(void *This, IUnknown *pToken) {
    LindaTTS *self = from_token(This);
    if (self->token) IUnknown_Release(self->token);
    self->token = pToken;
    if (pToken) IUnknown_AddRef(pToken);
    return S_OK;
}
static HRESULT STDMETHODCALLTYPE tok_get(void *This, IUnknown **ppToken) {
    LindaTTS *self = from_token(This);
    if (!ppToken) return E_POINTER;
    *ppToken = self->token;
    if (self->token) IUnknown_AddRef(self->token);
    return self->token ? S_OK : E_FAIL;
}

static const ISpTTSEngineVtbl_local g_engine_vtbl = {
    tts_qi, tts_addref, tts_release, tts_speak, tts_get_output_format
};
static const ISpObjectWithTokenVtbl_local g_token_vtbl = {
    tok_qi, tok_addref, tok_release, tok_set, tok_get
};

/* --- IClassFactory --- */
typedef struct {
    const IClassFactoryVtbl *lpVtbl;
    LONG ref;
} LindaTTSFactory;

static HRESULT STDMETHODCALLTYPE cf_qi(IClassFactory *This, REFIID riid, void **ppv) {
    if (!ppv) return E_POINTER;
    if (IsEqualIID(riid, &IID_IUnknown) || IsEqualIID(riid, &IID_IClassFactory)) {
        *ppv = This;
        This->lpVtbl->AddRef(This);
        return S_OK;
    }
    *ppv = NULL;
    return E_NOINTERFACE;
}
static ULONG STDMETHODCALLTYPE cf_addref(IClassFactory *This) {
    return (ULONG)InterlockedIncrement(&((LindaTTSFactory *)This)->ref);
}
static ULONG STDMETHODCALLTYPE cf_release(IClassFactory *This) {
    ULONG r = (ULONG)InterlockedDecrement(&((LindaTTSFactory *)This)->ref);
    if (r == 0) free(This);
    return r;
}
static HRESULT STDMETHODCALLTYPE cf_create(IClassFactory *This, IUnknown *outer, REFIID riid, void **ppv) {
    (void)This;
    if (outer) return CLASS_E_NOAGGREGATION;
    LindaTTS *obj = (LindaTTS *)calloc(1, sizeof(LindaTTS));
    if (!obj) return E_OUTOFMEMORY;
    obj->lpVtblEngine = &g_engine_vtbl;
    obj->lpVtblToken = &g_token_vtbl;
    obj->ref = 1;
    InterlockedIncrement(&g_lock_cnt);
    HRESULT hr = tts_qi(obj, riid, ppv);
    tts_release(obj);
    return hr;
}
static HRESULT STDMETHODCALLTYPE cf_lock(IClassFactory *This, BOOL fLock) {
    (void)This;
    if (fLock) InterlockedIncrement(&g_lock_cnt);
    else InterlockedDecrement(&g_lock_cnt);
    return S_OK;
}
static const IClassFactoryVtbl g_cf_vtbl = { cf_qi, cf_addref, cf_release, cf_create, cf_lock };

STDAPI DllGetClassObject(REFCLSID rclsid, REFIID riid, void **ppv) {
    if (!IsEqualCLSID(rclsid, &CLSID_LindaSpTTSEngine)) return CLASS_E_CLASSNOTAVAILABLE;
    LindaTTSFactory *cf = (LindaTTSFactory *)calloc(1, sizeof(LindaTTSFactory));
    if (!cf) return E_OUTOFMEMORY;
    cf->lpVtbl = &g_cf_vtbl;
    cf->ref = 1;
    HRESULT hr = cf_qi((IClassFactory *)cf, riid, ppv);
    cf_release((IClassFactory *)cf);
    return hr;
}

STDAPI DllCanUnloadNow(void) {
    return (g_lock_cnt == 0) ? S_OK : S_FALSE;
}

static void reg_set_str(HKEY root, const wchar_t *subkey, const wchar_t *name, const wchar_t *val, REGSAM sam) {
    HKEY hk = NULL;
    if (RegCreateKeyExW(root, subkey, 0, NULL, 0, KEY_WRITE | sam, NULL, &hk, NULL) == ERROR_SUCCESS) {
        RegSetValueExW(hk, name, 0, REG_SZ, (const BYTE *)val, (DWORD)((wcslen(val) + 1) * sizeof(wchar_t)));
        RegCloseKey(hk);
    }
}

STDAPI DllRegisterServer(void) {
    wchar_t modPath[MAX_PATH] = L"";
    GetModuleFileNameW(g_hinst, modPath, MAX_PATH);
    const wchar_t *clsid = L"{7D6E4A10-1B2C-4D3E-9F01-1234567890AB}";
    reg_set_str(HKEY_LOCAL_MACHINE, L"SOFTWARE\\Classes\\CLSID\\{7D6E4A10-1B2C-4D3E-9F01-1234567890AB}", NULL, L"Linda Wine SAPI5 TTS Engine", 0);
    reg_set_str(HKEY_LOCAL_MACHINE, L"SOFTWARE\\Classes\\CLSID\\{7D6E4A10-1B2C-4D3E-9F01-1234567890AB}\\InprocServer32", NULL, modPath, 0);
    reg_set_str(HKEY_LOCAL_MACHINE, L"SOFTWARE\\Classes\\CLSID\\{7D6E4A10-1B2C-4D3E-9F01-1234567890AB}\\InprocServer32", L"ThreadingModel", L"Both", 0);

    const wchar_t *tokId = L"HKEY_LOCAL_MACHINE\\SOFTWARE\\Microsoft\\Speech\\Voices\\Tokens\\LindaVoice";
    reg_set_str(HKEY_LOCAL_MACHINE, L"SOFTWARE\\Microsoft\\Speech\\Voices", L"DefaultTokenId", tokId, 0);
    reg_set_str(HKEY_LOCAL_MACHINE, L"SOFTWARE\\Microsoft\\Speech\\Voices", L"DefaultDefaultTokenId", tokId, 0);
    reg_set_str(HKEY_CURRENT_USER, L"SOFTWARE\\Microsoft\\Speech\\Voices", L"DefaultTokenId", tokId, 0);
    reg_set_str(HKEY_CURRENT_USER, L"SOFTWARE\\Microsoft\\Speech\\Voices", L"DefaultDefaultTokenId", tokId, 0);
    reg_set_str(HKEY_LOCAL_MACHINE, L"SOFTWARE\\Microsoft\\Speech\\Voices\\Tokens\\LindaVoice", NULL, L"Linda Wine SAPI5", 0);
    reg_set_str(HKEY_LOCAL_MACHINE, L"SOFTWARE\\Microsoft\\Speech\\Voices\\Tokens\\LindaVoice", L"409", L"Linda Wine SAPI5", 0);
    reg_set_str(HKEY_LOCAL_MACHINE, L"SOFTWARE\\Microsoft\\Speech\\Voices\\Tokens\\LindaVoice", L"CLSID", clsid, 0);
    reg_set_str(HKEY_LOCAL_MACHINE, L"SOFTWARE\\Microsoft\\Speech\\Voices\\Tokens\\LindaVoice\\Attributes", L"Language", L"409", 0);
    reg_set_str(HKEY_LOCAL_MACHINE, L"SOFTWARE\\Microsoft\\Speech\\Voices\\Tokens\\LindaVoice\\Attributes", L"Name", L"Linda Wine SAPI5", 0);
    reg_set_str(HKEY_LOCAL_MACHINE, L"SOFTWARE\\Microsoft\\Speech\\Voices\\Tokens\\LindaVoice\\Attributes", L"Age", L"Adult", 0);
    reg_set_str(HKEY_LOCAL_MACHINE, L"SOFTWARE\\Microsoft\\Speech\\Voices\\Tokens\\LindaVoice\\Attributes", L"Gender", L"Neutral", 0);
    reg_set_str(HKEY_LOCAL_MACHINE, L"SOFTWARE\\Microsoft\\Speech\\Voices\\Tokens\\LindaVoice\\Attributes", L"Vendor", L"Linda", 0);
    return S_OK;
}

STDAPI DllUnregisterServer(void) {
    /* Mirror of DllRegisterServer: regsvr32 /u must leave the prefix clean. */
    RegDeleteTreeW(HKEY_LOCAL_MACHINE, L"SOFTWARE\\Classes\\CLSID\\{7D6E4A10-1B2C-4D3E-9F01-1234567890AB}");
    RegDeleteTreeW(HKEY_LOCAL_MACHINE, L"SOFTWARE\\Microsoft\\Speech\\Voices\\Tokens\\LindaVoice");
    RegDeleteKeyValueW(HKEY_LOCAL_MACHINE, L"SOFTWARE\\Microsoft\\Speech\\Voices", L"DefaultTokenId");
    RegDeleteKeyValueW(HKEY_LOCAL_MACHINE, L"SOFTWARE\\Microsoft\\Speech\\Voices", L"DefaultDefaultTokenId");
    RegDeleteKeyValueW(HKEY_CURRENT_USER, L"SOFTWARE\\Microsoft\\Speech\\Voices", L"DefaultTokenId");
    RegDeleteKeyValueW(HKEY_CURRENT_USER, L"SOFTWARE\\Microsoft\\Speech\\Voices", L"DefaultDefaultTokenId");
    return S_OK;
}

BOOL WINAPI DllMain(HINSTANCE hinst, DWORD reason, LPVOID reserved) {
    (void)reserved;
    if (reason == DLL_PROCESS_ATTACH) {
        g_hinst = hinst;
    } else if (reason == DLL_PROCESS_DETACH) {
        if (g_ctrl_ring) UnmapViewOfFile(g_ctrl_ring);
        if (g_ctrl_map) CloseHandle(g_ctrl_map);
        g_ctrl_ring = NULL;
        g_ctrl_map = NULL;
    }
    return TRUE;
}
