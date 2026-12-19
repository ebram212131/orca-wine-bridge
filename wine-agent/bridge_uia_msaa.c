/*
 * bridge_uia_msaa.c — UI Automation (patterns + ControlViewWalker) and MSAA
 * child/location/shortcut protocol support.
 */

#include "bridge.h"

void query_msaa_extra(IAccessible *ia, LONG idChild, ControlProps *props) {
    if (!ia) return;
    VARIANT varChild;
    VariantInit(&varChild);
    varChild.vt = VT_I4;
    varChild.lVal = idChild;

    BSTR bShortcut = NULL;
    if (SUCCEEDED(IAccessible_get_accKeyboardShortcut(ia, varChild, &bShortcut)) && bShortcut) {
        if (bShortcut[0] && !props->shortcut[0]) {
            wcsncpy(props->shortcut, bShortcut, 127);
            props->shortcut[127] = L'\0';
        }
        SysFreeString(bShortcut);
    }

    if (!props->haveRect && idChild > 0) {
        long x = 0, y = 0, w = 0, h = 0;
        if (SUCCEEDED(IAccessible_accLocation(ia, &x, &y, &w, &h, varChild)) && (w > 0 || h > 0)) {
            props->itemRect.left = x;
            props->itemRect.top = y;
            props->itemRect.right = x + w;
            props->itemRect.bottom = y + h;
            props->haveRect = TRUE;
        }
    }
}

static IUIAutomationElement *resolve_uia_element(HWND hwnd, LONG idChild) {
    if (!g_uia || !hwnd || !IsWindow(hwnd)) return NULL;

    IUIAutomationElement *root = NULL;
    if (idChild == CHILDID_SELF) {
        IUIAutomationElement *focused = NULL;
        if (SUCCEEDED(IUIAutomation_GetFocusedElement(g_uia, &focused)) && focused) {
            UIA_HWND fhwnd = NULL;
            if (SUCCEEDED(IUIAutomationElement_get_CurrentNativeWindowHandle(focused, &fhwnd)) &&
                (HWND)fhwnd == hwnd) {
                return focused;
            }
            IUIAutomationElement_Release(focused);
        }
    }

    if (FAILED(IUIAutomation_ElementFromHandle(g_uia, (UIA_HWND)hwnd, &root)) || !root) {
        return NULL;
    }
    if (idChild <= 0) {
        return root;
    }

    IUIAutomationTreeWalker *walker = NULL;
    if (FAILED(IUIAutomation_get_ControlViewWalker(g_uia, &walker)) || !walker) {
        IUIAutomationElement_Release(root);
        return NULL;
    }

    IUIAutomationElement *cur = NULL;
    HRESULT hr = IUIAutomationTreeWalker_GetFirstChildElement(walker, root, &cur);
    IUIAutomationElement_Release(root);
    if (FAILED(hr) || !cur) {
        IUIAutomationTreeWalker_Release(walker);
        return NULL;
    }

    for (LONG idx = 1; idx < idChild && cur; idx++) {
        IUIAutomationElement *nxt = NULL;
        hr = IUIAutomationTreeWalker_GetNextSiblingElement(walker, cur, &nxt);
        IUIAutomationElement_Release(cur);
        cur = SUCCEEDED(hr) ? nxt : NULL;
    }
    IUIAutomationTreeWalker_Release(walker);
    return cur;
}

void enrich_uia_control(HWND hwnd, LONG idChild, ControlProps *props,
                        BSTR *uiaName, BSTR *uiaVal, BSTR *uiaDesc) {
    if (!g_uia) return;
    IUIAutomationElement *elem = resolve_uia_element(hwnd, idChild);
    if (!elem) return;

    if (!props->haveName) {
        IUIAutomationElement_get_CurrentName(elem, uiaName);
    }
    if (props->uiaType == 0) {
        CONTROLTYPEID ct = 0;
        if (SUCCEEDED(IUIAutomationElement_get_CurrentControlType(elem, &ct))) {
            props->uiaType = (int)ct;
        }
    }
    if (!props->haveRect && idChild > 0) {
        RECT r = {0, 0, 0, 0};
        if (SUCCEEDED(IUIAutomationElement_get_CurrentBoundingRectangle(elem, &r)) &&
            (r.right > r.left || r.bottom > r.top)) {
            props->itemRect = r;
            props->haveRect = TRUE;
        }
    }
    if (!props->shortcut[0]) {
        BSTR bAcc = NULL;
        if (SUCCEEDED(IUIAutomationElement_get_CurrentAcceleratorKey(elem, &bAcc)) && bAcc) {
            if (bAcc[0]) {
                wcsncpy(props->shortcut, bAcc, 127);
                props->shortcut[127] = L'\0';
            }
            SysFreeString(bAcc);
        }
    }

    if (!props->haveVal) {
        VARIANT vVal;
        VariantInit(&vVal);
        if (SUCCEEDED(IUIAutomationElement_GetCurrentPropertyValue(elem, UIA_ValueValuePropertyId, &vVal)) &&
            vVal.vt == VT_BSTR && vVal.bstrVal) {
            *uiaVal = SysAllocString(vVal.bstrVal);
        }
        VariantClear(&vVal);
    }

    /* TogglePattern state */
    VARIANT vTog;
    VariantInit(&vTog);
    if (SUCCEEDED(IUIAutomationElement_GetCurrentPropertyValue(elem, UIA_ToggleToggleStatePropertyId, &vTog)) &&
        vTog.vt == VT_I4) {
        if (vTog.lVal == 1) props->states |= STATE_SYSTEM_CHECKED;
        else if (vTog.lVal == 2) props->states |= STATE_SYSTEM_MIXED;
    }
    VariantClear(&vTog);

    /* ExpandCollapsePattern state */
    VARIANT vExp;
    VariantInit(&vExp);
    if (SUCCEEDED(IUIAutomationElement_GetCurrentPropertyValue(elem, UIA_ExpandCollapseExpandCollapseStatePropertyId, &vExp)) &&
        vExp.vt == VT_I4) {
        if (vExp.lVal == 1 || vExp.lVal == 2) props->states |= STATE_SYSTEM_EXPANDED;
        else if (vExp.lVal == 0) props->states |= STATE_SYSTEM_COLLAPSED;
    }
    VariantClear(&vExp);

    /* SelectionItemPattern state */
    VARIANT vSel;
    VariantInit(&vSel);
    if (SUCCEEDED(IUIAutomationElement_GetCurrentPropertyValue(elem, UIA_SelectionItemIsSelectedPropertyId, &vSel)) &&
        vSel.vt == VT_BOOL && vSel.boolVal) {
        props->states |= STATE_SYSTEM_SELECTED;
    }
    VariantClear(&vSel);

    /* RangeValuePattern fallback */
    if (!props->haveVal && !*uiaVal) {
        VARIANT vRng;
        VariantInit(&vRng);
        if (SUCCEEDED(IUIAutomationElement_GetCurrentPropertyValue(elem, UIA_RangeValueValuePropertyId, &vRng)) &&
            vRng.vt == VT_R8) {
            wchar_t rbuf[64];
            swprintf(rbuf, 64, L"%.2f", vRng.dblVal);
            *uiaVal = SysAllocString(rbuf);
        }
        VariantClear(&vRng);
    }

    /* GridItemPattern row/col */
    VARIANT vRow, vCol, vRSpan, vCSpan;
    VariantInit(&vRow);
    VariantInit(&vCol);
    VariantInit(&vRSpan);
    VariantInit(&vCSpan);
    if (SUCCEEDED(IUIAutomationElement_GetCurrentPropertyValue(elem, UIA_GridItemRowPropertyId, &vRow)) &&
        vRow.vt == VT_I4) {
        props->row = vRow.lVal + 1;
    }
    if (SUCCEEDED(IUIAutomationElement_GetCurrentPropertyValue(elem, UIA_GridItemColumnPropertyId, &vCol)) &&
        vCol.vt == VT_I4) {
        props->col = vCol.lVal + 1;
    }
    if (SUCCEEDED(IUIAutomationElement_GetCurrentPropertyValue(elem, UIA_GridItemRowSpanPropertyId, &vRSpan)) &&
        vRSpan.vt == VT_I4) {
        props->rowSpan = vRSpan.lVal;
    }
    if (SUCCEEDED(IUIAutomationElement_GetCurrentPropertyValue(elem, UIA_GridItemColumnSpanPropertyId, &vCSpan)) &&
        vCSpan.vt == VT_I4) {
        props->colSpan = vCSpan.lVal;
    }
    VariantClear(&vRow);
    VariantClear(&vCol);
    VariantClear(&vRSpan);
    VariantClear(&vCSpan);

    /* FullDescription / HelpText as the description fallback — the official
     * Linda walker reads both, and NVDA prefers FullDescription. */
    if (uiaDesc && !*uiaDesc) {
        VARIANT vFull;
        VariantInit(&vFull);
        if (SUCCEEDED(IUIAutomationElement_GetCurrentPropertyValue(elem, UIA_FullDescriptionPropertyId, &vFull)) &&
            vFull.vt == VT_BSTR && vFull.bstrVal && vFull.bstrVal[0]) {
            *uiaDesc = SysAllocString(vFull.bstrVal);
        }
        VariantClear(&vFull);
    }
    if (uiaDesc && !*uiaDesc) {
        VARIANT vHelp;
        VariantInit(&vHelp);
        if (SUCCEEDED(IUIAutomationElement_GetCurrentPropertyValue(elem, UIA_HelpTextPropertyId, &vHelp)) &&
            vHelp.vt == VT_BSTR && vHelp.bstrVal && vHelp.bstrVal[0]) {
            *uiaDesc = SysAllocString(vHelp.bstrVal);
        }
        VariantClear(&vHelp);
    }

    /* PositionInSet / SizeOfSet / Level — fill only the gaps the Win32 and
     * MSAA inspection did not cover (Linda fills these unconditionally; the
     * CommCtrl walkers here already know exact list/tree/tab positions). */
    if (props->posIdx <= 0 || props->posTotal <= 0) {
        VARIANT vPos, vSize;
        VariantInit(&vPos);
        VariantInit(&vSize);
        if (SUCCEEDED(IUIAutomationElement_GetCurrentPropertyValue(elem, UIA_PositionInSetPropertyId, &vPos)) &&
            vPos.vt == VT_I4 && vPos.lVal > 0) {
            props->posIdx = vPos.lVal;
        }
        if (SUCCEEDED(IUIAutomationElement_GetCurrentPropertyValue(elem, UIA_SizeOfSetPropertyId, &vSize)) &&
            vSize.vt == VT_I4 && vSize.lVal > 0) {
            props->posTotal = vSize.lVal;
        }
        VariantClear(&vPos);
        VariantClear(&vSize);
    }
    if (props->posLevel <= 0) {
        VARIANT vLvl;
        VariantInit(&vLvl);
        if (SUCCEEDED(IUIAutomationElement_GetCurrentPropertyValue(elem, UIA_LevelPropertyId, &vLvl)) &&
            vLvl.vt == VT_I4 && vLvl.lVal > 0) {
            props->posLevel = vLvl.lVal;
        }
        VariantClear(&vLvl);
    }

    /* Password flag from UIA when MSAA missed it (modern edit boxes report
     * IsPassword but expose no ES_PASSWORD style to cross-process reads). */
    {
        VARIANT vPw;
        VariantInit(&vPw);
        if (SUCCEEDED(IUIAutomationElement_GetCurrentPropertyValue(elem, UIA_IsPasswordPropertyId, &vPw)) &&
            vPw.vt == VT_BOOL && vPw.boolVal) {
            props->states |= STATE_SYSTEM_PROTECTED;
        }
        VariantClear(&vPw);
    }

    IUIAutomationElement_Release(elem);
}

BOOL enum_uia_children(HWND hwnd, char **buf, size_t *cap, size_t *len, int *first) {
    if (!g_uia || !hwnd || !IsWindow(hwnd)) return FALSE;
    IUIAutomationElement *root = NULL;
    if (FAILED(IUIAutomation_ElementFromHandle(g_uia, (UIA_HWND)hwnd, &root)) || !root) {
        return FALSE;
    }
    IUIAutomationTreeWalker *walker = NULL;
    if (FAILED(IUIAutomation_get_ControlViewWalker(g_uia, &walker)) || !walker) {
        IUIAutomationElement_Release(root);
        return FALSE;
    }
    IUIAutomationElement *cur = NULL;
    HRESULT hr = IUIAutomationTreeWalker_GetFirstChildElement(walker, root, &cur);
    IUIAutomationElement_Release(root);
    if (FAILED(hr) || !cur) {
        IUIAutomationTreeWalker_Release(walker);
        return FALSE;
    }

    int idx = 1;
    int limit = 100;
    while (cur && limit-- > 0) {
        if (!*first) append_str(buf, cap, len, ",");
        *first = 0;
        serialize_node(hwnd, OBJID_CLIENT, idx, buf, cap, len);
        idx++;
        IUIAutomationElement *nxt = NULL;
        hr = IUIAutomationTreeWalker_GetNextSiblingElement(walker, cur, &nxt);
        IUIAutomationElement_Release(cur);
        cur = SUCCEEDED(hr) ? nxt : NULL;
    }
    if (cur) IUIAutomationElement_Release(cur);
    IUIAutomationTreeWalker_Release(walker);
    return (idx > 1);
}

BOOL do_uia_action(HWND hwnd, LONG idChild) {
    IUIAutomationElement *elem = resolve_uia_element(hwnd, idChild);
    if (!elem) return FALSE;
    BOOL ok = FALSE;

    IUnknown *unk = NULL;
    if (SUCCEEDED(IUIAutomationElement_GetCurrentPattern(elem, UIA_InvokePatternId, &unk)) && unk) {
        IUIAutomationInvokePattern *inv = NULL;
        if (SUCCEEDED(IUnknown_QueryInterface(unk, &IID_IUIAutomationInvokePattern, (void **)&inv)) && inv) {
            if (SUCCEEDED(IUIAutomationInvokePattern_Invoke(inv))) ok = TRUE;
            IUIAutomationInvokePattern_Release(inv);
        }
        IUnknown_Release(unk);
    }
    if (!ok && SUCCEEDED(IUIAutomationElement_GetCurrentPattern(elem, UIA_TogglePatternId, &unk)) && unk) {
        IUIAutomationTogglePattern *tog = NULL;
        if (SUCCEEDED(IUnknown_QueryInterface(unk, &IID_IUIAutomationTogglePattern, (void **)&tog)) && tog) {
            if (SUCCEEDED(IUIAutomationTogglePattern_Toggle(tog))) ok = TRUE;
            IUIAutomationTogglePattern_Release(tog);
        }
        IUnknown_Release(unk);
    }
    if (!ok && SUCCEEDED(IUIAutomationElement_GetCurrentPattern(elem, UIA_ExpandCollapsePatternId, &unk)) && unk) {
        IUIAutomationExpandCollapsePattern *ec = NULL;
        if (SUCCEEDED(IUnknown_QueryInterface(unk, &IID_IUIAutomationExpandCollapsePattern, (void **)&ec)) && ec) {
            enum ExpandCollapseState st = ExpandCollapseState_Collapsed;
            IUIAutomationExpandCollapsePattern_get_CurrentExpandCollapseState(ec, &st);
            HRESULT hr = (st == ExpandCollapseState_Expanded)
                ? IUIAutomationExpandCollapsePattern_Collapse(ec)
                : IUIAutomationExpandCollapsePattern_Expand(ec);
            if (SUCCEEDED(hr)) ok = TRUE;
            IUIAutomationExpandCollapsePattern_Release(ec);
        }
        IUnknown_Release(unk);
    }
    if (!ok && SUCCEEDED(IUIAutomationElement_GetCurrentPattern(elem, UIA_SelectionItemPatternId, &unk)) && unk) {
        IUIAutomationSelectionItemPattern *si = NULL;
        if (SUCCEEDED(IUnknown_QueryInterface(unk, &IID_IUIAutomationSelectionItemPattern, (void **)&si)) && si) {
            if (SUCCEEDED(IUIAutomationSelectionItemPattern_Select(si))) ok = TRUE;
            IUIAutomationSelectionItemPattern_Release(si);
        }
        IUnknown_Release(unk);
    }

    IUIAutomationElement_Release(elem);
    return ok;
}

BOOL set_uia_value(HWND hwnd, LONG idChild, const wchar_t *val) {
    if (!val) return FALSE;
    IUIAutomationElement *elem = resolve_uia_element(hwnd, idChild);
    if (!elem) return FALSE;
    BOOL ok = FALSE;

    IUnknown *unk = NULL;
    if (SUCCEEDED(IUIAutomationElement_GetCurrentPattern(elem, UIA_ValuePatternId, &unk)) && unk) {
        IUIAutomationValuePattern *vp = NULL;
        if (SUCCEEDED(IUnknown_QueryInterface(unk, &IID_IUIAutomationValuePattern, (void **)&vp)) && vp) {
            BSTR b = SysAllocString(val);
            if (b) {
                if (SUCCEEDED(IUIAutomationValuePattern_SetValue(vp, b))) ok = TRUE;
                SysFreeString(b);
            }
            IUIAutomationValuePattern_Release(vp);
        }
        IUnknown_Release(unk);
    }
    if (!ok && SUCCEEDED(IUIAutomationElement_GetCurrentPattern(elem, UIA_RangeValuePatternId, &unk)) && unk) {
        IUIAutomationRangeValuePattern *rv = NULL;
        if (SUCCEEDED(IUnknown_QueryInterface(unk, &IID_IUIAutomationRangeValuePattern, (void **)&rv)) && rv) {
            double d = wcstod(val, NULL);
            if (SUCCEEDED(IUIAutomationRangeValuePattern_SetValue(rv, d))) ok = TRUE;
            IUIAutomationRangeValuePattern_Release(rv);
        }
        IUnknown_Release(unk);
    }

    IUIAutomationElement_Release(elem);
    return ok;
}
