"""Pinned ordinary WeLink 7.59.1 conference adaptations (not the HIT frontend).

Only small authored deltas are public. The exact original bundles remain private
inputs. Build all edits in memory and reject a changed base/anchor before writing
any copied frontend file. Native providers retain authentication, admission,
permission and operation-receipt ownership.
"""

import hashlib
from pathlib import Path


BASES = {
    "plugin/conference/dist/index.html": "492c4b811fc45a5785d82c22c2c56466e739aa927a7af0abf77359274eb20e92",
    "plugin/conference/dist/js/hwmService.js": "f2130ff4a34707eeacefb73dedecc93cbc761586eaebce1d2162d37a20748862",
    "plugin/conference/dist/js/bundle.js": "65352d8d1070b4e9e60a2f62f1ca7fe32fa4a8d4de6b12f4c3cdb4458461a6e0",
    "plugin/conference/dist/js/listenAndNote.js": "fe263d68ea8fc499d2a2b5e80f22a7e5ee52c6184c355606d9c30b9054e69a93",
    "plugin/callRecord/dist/keypad.html": "c0ab49c3bd1a28c3810ca4dbf8038b1d7e529cd741997d34cb9c3a7beda8e779",
    "plugin/callRecord/dist/callRecord.html": "6f6c9a4b32c0f768eeecd80c10049bd069e7e229656657d5fa2fc3811c47e67a",
    "plugin/callRecord/dist/js/keypad.js": "daa5dfd5615b0ad1af294b596b1d91fa8c8c1c4352b7cecbeaa6786e3a6b935d",
    "plugin/callRecord/dist/js/callRecord.js": "1dd423fc2a9c3d3e19c387f84027223abf93e7a9f812c2d535fd24933c643ef9",
}


class _Patch:
    def __init__(self, app, relative, require):
        self.path = app / relative
        self.require = require
        self.relative = relative
        require(all(not parent.is_symlink() for parent in (self.path, *self.path.parents)),
                f"Ordinary conference input traverses a symlink: {relative}")
        require(self.path.is_file() and self.path.stat().st_nlink == 1,
                f"Ordinary conference target must be an independent copied file: {relative}")
        data = self.path.read_bytes()
        require(hashlib.sha256(data).hexdigest() == BASES[relative],
                f"Ordinary WeLink 7.59.1 conference base mismatch: {relative}")
        self.source = data.decode("utf-8")
        self.edits = []

    def replace(self, before, after):
        self.require(self.source.count(before) == 1,
                     f"Ordinary conference anchor mismatch in {self.relative}: {before[:96]}")
        start = self.source.index(before)
        self.edits.append((start, start + len(before), after))

    def descriptor(self, start, end, name, value):
        # Offsets are compatibility metadata from the original webpack AST, not
        # offsets into an already patched file. The whole base is hash-pinned.
        before = self.source[start:end]
        marker = '{key:"' + name + '",value:'
        self.require(before.startswith(marker) and before.endswith("}"),
                     f"Ordinary descriptor mismatch: {self.relative}: {name}")
        self.edits.append((start, end, marker + value + "}"))
    def between(self, before, after, value):
        self.require(self.source.count(before) == 1 and self.source.count(after) == 1,
                     f"Ordinary conference region mismatch: {self.relative}: {before[:72]}")
        start, stop = self.source.index(before), self.source.index(after)
        self.require(stop > start, f"Ordinary conference region order changed: {self.relative}")
        self.edits.append((start, stop, value))


    def facade(self, name, value):
        # Module 68's static facade. The next descriptor delimiter was inspected
        # in this exact base; no other webpack class is selected by a short name.
        start, end = 141649, 159635
        marker = '{key:"' + name + '",value:'
        region = self.source[start:end]
        self.require(region.count(marker) == 1, f"Ordinary service facade missing: {name}")
        begin = start + region.index(marker)
        stop = self.source.find('},{key:', begin, end)
        self.require(stop >= begin, f"Ordinary service facade boundary missing: {name}")
        self.descriptor(begin, stop + 1, name, value)

    def result(self):
        edits = sorted(self.edits)
        cursor, parts = 0, []
        for start, end, value in edits:
            self.require(start >= cursor, f"Overlapping ordinary conference edits: {self.relative}")
            parts.extend((self.source[cursor:start], value))
            cursor = end
        parts.append(self.source[cursor:])
        self.require(edits, f"No ordinary conference adaptation planned: {self.relative}")
        return "".join(parts).encode("utf-8")


_NATIVE_RESOLVER = r'''async invite=>{
    const unavailable=()=>({failure:window.__welinkInvitation.failure("ISSUED_SITE_UNAVAILABLE")});
    try{
        const prepared=await Pedestal.callMethod("method://private_conference/hwm/prepareInvitationResolver");
        if(prepared?.ok!==true)return unavailable();
        const receipt=await window.require("electron").ipcRenderer.invoke("welink-native-meeting-v1",{
            kind:"resolve-invitation",confId:invite.confId,password:invite.password,
            expectedPrefix:invite.idPrefix,joinType:invite.joinType});
        if(receipt?.tag!=="welink-invitation-resolution-v1")return unavailable();
        if(receipt.ok!==true){const code=receipt.error?.code;
            return{failure:window.__welinkInvitation.failure([
                "INVALID_MEETING_INVITATION","ISSUER_CONTEXT_UNAVAILABLE","ISSUER_REQUEST_UNAVAILABLE",
                "ISSUER_REQUEST_TIMEOUT","ISSUER_REDIRECT_UNAVAILABLE","ISSUER_CHANGED"
            ].includes(code)?code:"ISSUED_SITE_UNAVAILABLE")};}
        if(!receipt.response||typeof receipt.response.result!=="boolean"||!receipt.response.recv_body||
            typeof receipt.response.recv_body!=="object"||Array.isArray(receipt.response.recv_body)||
            typeof receipt.requestURL!=="string")return unavailable();
        return{response:receipt.response,requestURL:receipt.requestURL};
    }catch(_){return unavailable();}
}'''


def _service(p):
    _audio_choice(p, "l")
    # Original module 29 still owns command envelopes/notification dispatch;
    # only the loader and module 68's Windows/Mac facade change providers.
    p.descriptor(65440, 66151, "loadLibrary", 'function(){return window.require('
                 'window.require("path").resolve(window.__dirname,"../../../native/meeting_renderer.js"))'
                 '.loadLibrary({window,Pedestal})}')
    p.replace('se=2===window.envInfo.versionType?$.getInstance():Object(a.b)()?j.getInstance():k.getInstance(),window.confService=se;',
              'se=window.require(window.require("path").resolve(window.__dirname,'
              '"../../../native/meeting_service.js")).createService({window,Pedestal,sdk:s.a,getStore:()=>S.a})'
              '.bindAppHandlers({invite:()=>Object(D.a)(),participant:person=>Object(v.a)(person),'
              'minutes:()=>x(),listenAndNote:()=>F(),confState:status=>{'
              'if(status!==3)S.a.setStore("isOtherCorpConf",void 0);w.a.dispatchConfState(status)},'
              'meetingLeft:()=>re.sendConfNoteCardApi()});window.confService=se;')
    # Ordinary's UI builders take their image-directory argument at call time;
    # the native policy builder invokes these two methods without that argument.
    p.replace('key:"getCustomMinutesData",value:function(e,t){',
              'key:"getCustomMinutesData",value:function(e,t=n(89).join(Pedestal.getAddonPath(),"conference/dist/img")){')
    p.replace('key:"getCustomNoteData",value:async function(e){',
              'key:"getCustomNoteData",value:async function(e=n(89).join(Pedestal.getAddonPath(),"conference/dist/img")){')
    p.between('s.a.setNotifyFunc(28,e=>{', ',s.a.setNotifyFunc(29,e=>{',
              's.a.setNotifyFunc(28,e=>{se.handleNativeTokenNotification(e)})')
    p.facade("init", 'async function(){await se.initAuth();const status=await Pedestal.callMethod('
             '"method://pedestal/getCurrLoginStatus",{entry:"conference plugin init"});'
             'return Object(o.b)({...status,entry:"init"})}')
    # On a cold guest launch module 444 sees no login transition. Reuse the
    # original guest watermark (438.a) and toolbar builders before admission.
    p.replace('m=async()=>{await o.default.setWaterMark({color:1,content:""})}',
              'm=async()=>{return o.default.setWaterMark({color:1,content:""})}')
    p.facade("enterAnonymousConfWithConfId", r'''async function(params){
        const guest=()=>S.a.getStore("isUserLogined")===false && !S.a.getStore("loginIntent") && !se.bridge.account;
        if(!guest())return se.enterAnonymousConfWithConfId(params);
        const {intent,generation}=se.bridge;
        const current=()=>{
            se.requireSession(intent);
            if(!guest()||se.bridge.generation!==generation)
                throw Object.assign(new Error("Guest meeting owner changed"),{code:"SESSION_CHANGED"});
        };
        try{
            current();
            const watermark=await n(438).a();
            current();
            if(watermark.result!==0){await i(watermark.param);return watermark}
            const toolbar=await se.sendCancelConfigUISdk();
            current();
            if(toolbar.result!==0 && !(toolbar.param?.reason_code==="UI_POLICY_PARTIAL" && toolbar.param.applied===true)){
                await i(toolbar.param);return toolbar;
            }
            const detail=await se.sendOpenDetailConfigUISdk(false);
            current();
            if(detail.result!==0){await i(detail.param);return detail}
        }catch(error){
            const failure=se.rejected(error);await i(failure.param);return failure;
        }
        return se.enterAnonymousConfWithConfId(params);
    }''')
    direct = (
        "initConf", "setProxy", "openNetDetect", "openMediaSet", "usgLogin", "setSelfInfo",
        "usgLogout", "getUsgToken", "joinConfByID", "startCall",
        "setMicState", "setCameraState", "setRecordTipState", "setNoiseReduce", "setDisconnectAudio",
        "setWaterMark", "startCtdCall", "createConf", "getVMRList", "changeVmrInfo", "oneKeyEnterConf",
        "getConfInfo", "addConfAttendee", "sendConfigUISdk", "sendCancelConfigUISdk",
        "sendCancelFeedbackConfigUISdk", "sendUpdateOneRoomConfigUISdk", "sendOpenDetailConfigUISdk",
        "sendExtMeetingConfigUISdk", "newJoinConfByLink", "setCAVerification", "getConfPstnNumber",
        "setShowMeetingWindow", "setUserSavePath", "setShareScreenPermission", "setPicPath",
        "getConfWindowInfo", "getConfWindowPic", "sendGuestInviteBtnShowConfigUISdk",
        "callOtherNumBtnConfigUISdk", "setCorpDepartMentInfo", "setLogPath", "agreeVoiceprintStatement",
        "showVoiceprintRecordWindow", "configVoiceprintRecordWindow", "setEnableCapability", "getErrorMessage",
    )
    for name in direct:
        p.facade(name, 'function(...args){return se.' + name + '(...args)}')
    p.facade("getRenderWindowInfo", 'function(params){return se.getRenderWindowInfo('
             'typeof params==="boolean"?{isSavePic:params}:params)}')
    p.replace('await this.initConf();let{languageCode:t}', 'await se.initAuth();let{languageCode:t}')
    # These are genuine owner operations; no temporary Windows SDK init, local
    # optimistic success or local-call record is substituted for their receipts.
    added = ("prepareInvitationResolver", "getPendingCall", "cancelPendingCall", "exitConf")
    position = 141649
    p.edits.append((position, position, "".join(
        '{key:"' + name + '",value:e=>se.' + name + '(e)},' for name in added)))
    marker = '"method://private_conference/hwm/startCtdCall":'
    p.replace(marker, "".join('"method://private_conference/hwm/' + name + '":e=>g.default.'
                             + name + '(e),' for name in added[:3]) + marker)
    p.replace('"method://private_conference/hwm/getRenderWindowInfoList":async({isSavePic:e})=>await g.default.getRenderWindowInfo({isSavePic:e})',
              '"method://private_conference/hwm/getRenderWindowInfoList":e=>g.default.getRenderWindowInfo(e)')
    p.replace('M.info("newJoinConfByLink",Object(h.a)(e));', 'M.info("newJoinConfByLink");')
    p.replace('t&&0===t.result&&"darwin"!==process.platform&&window.dispatchEvent(',
              't&&0===t.result&&"win32"===process.platform&&window.dispatchEvent(')
    p.between('"broadcast://pedestal/logoutNotice":async e=>{',
              ',"broadcast://pedestal.login/middleTenantConfigChange":',
              '"broadcast://pedestal/logoutNotice":async e=>{if(e?.isTray)return await g.default.exitConf()}')
    # Native details use the management DTO conf_id, while ordinary's module 52
    # consumes confId and a separate tenant store (HIT consumed the DTO directly).
    p.replace('window.addEventListener("confInfoChange",async e=>{const t=e.detail;',
              'window.addEventListener("confInfoChange",async e=>{const t={...e.detail,'
              'confId:e.detail.confId||e.detail.conf_id};')
    p.replace('privateConfId:f,supportGuestInviteAttendee:m}',
              'privateConfId:f,supportGuestInviteAttendee:m,isOtherCorpConf:t.isOtherCorpConf}')
    p.replace('y.test(t.guest_join_uri)?h.confId=y.exec(t.guest_join_uri)[0]:h.confId=t.confId,a.setStore("confInfo",h)',
              'typeof t.displayConferenceId==="string"?h.confId=t.displayConferenceId:'
              'y.test(t.guest_join_uri)?h.confId=y.exec(t.guest_join_uri)[0]:h.confId=t.confId,'
              'a.setStore("isOtherCorpConf",t.isOtherCorpConf),a.setStore("confInfo",h)')
    p.replace('t&&n?s.default.setShareScreenPermission("0"!==e):',
              't&&(n||typeof n!=="boolean")?s.default.setShareScreenPermission('
              'typeof n!=="boolean"?"1"===e:"0"!==e):')
    p.replace('conferencePrefix:[],isOtherCorpConf:!1}', 'conferencePrefix:[],isOtherCorpConf:void 0}')
    # Preserve the original user/tenant policy but reject late account work.
    p.replace('isNullOrEmpty(t)||t.result&&-1===t.result?d.error("[func initUserInfo]',
              'if(!i.a.getStore("isUserLogined")||!i.a.getStore("loginIntent")||'
              'i.a.getStore("uuid")!==e)return{result:1,param:{reason_code:"SESSION_CHANGED"}};'
              'isNullOrEmpty(t)||t.result&&-1===t.result?d.error("[func initUserInfo]')
    p.replace('const t=await Pedestal.callMethod("method://pedestal/getMiddleTenantConfig");'
              'd.info("[func initWaterMarkConfig]',
              'const identity={uuid:i.a.getStore("uuid"),intent:i.a.getStore("loginIntent")};'
              'const t=await Pedestal.callMethod("method://pedestal/getMiddleTenantConfig");'
              'if(!i.a.getStore("isUserLogined")||i.a.getStore("uuid")!==identity.uuid||'
              'i.a.getStore("loginIntent")!==identity.intent)return{result:1,param:{reason_code:"SESSION_CHANGED"}};'
              'd.info("[func initWaterMarkConfig]')

    p.replace('let t={conf_id:e.confId},n=await this.getConfInfo(t);',
              'let t={conf_id:e.privateConfId||e.confId},n=await this.getConfInfo(t);')

def _notes(p):
    marker = ',me=async e=>{var t;const{param:{filePath:n=""}}=e;'
    p.replace(marker, ',nativeRenderNotes=Object.defineProperty(window,"__welinkRenderNotes",{value:'
              'window.require(window.require("path").resolve(window.__dirname,'
              '"../../../native/meeting_render_notes.js"))}).__welinkRenderNotes,'
              'nativeNoteContext=()=>({conferenceId:c.getStore("conferenceID"),noteId:c.getStore("noteId")})' + marker)
    p.replace('ge.info("[func handlePicPath] payload = ",e),me(e)', 'return nativeRenderNotes.receive(e)')
    p.replace('let{hasShare:e}=n.props;e?window.Toast({content:language.GET_IMG_TIPS}):'
              'Pedestal.callMethod("method://private_conference/hwm/getRenderWindowInfoList",{isSavePic:!0})',
              'if(n.props.hasShare)return window.Toast({content:language.GET_IMG_TIPS});'
              'return nativeRenderNotes.request({Pedestal,getContext:nativeNoteContext,insert:me,'
              'notify:({message})=>window.Toast({content:message})})')
    upload = 'await Object(p.a)({filePath:n,noteId:r});'
    p.replace(upload, upload + 'if(!nativeRenderNotes.current(e,nativeNoteContext()))'
              'throw Object.assign(Error("会议或笔记已切换，未插入截图"),{code:"NOTE_CONTEXT_CHANGED"});'
              'if(!a)throw Object.assign(Error("上传未返回截图地址"),{code:"NOTE_UPLOAD_UNCONFIRMED"});')
    p.replace('let d,m=document.getElementsByTagName("img");try{m.forEach(e=>{if(e.src===a)throw d=e,'
              'new Error("LoopInterrupt")})}catch(e){if("LoopInterrupt"!==e.message)throw e}'
              'ue.info("[func _getConfImg], imgDom: ",d),d.onload=function(){Object(_.d)("screenshot"),u&&Object(_.g)()}',
              'const root=u?document:(l.getDoc?.()||document),imgs=root.getElementsByTagName("img");'
              'let d;for(let k=imgs.length-1;k>=0;k--){if(imgs[k].src===a){d=imgs[k];break}}'
              'const loaded=()=>{if(c.getStore("noteId")===r){Object(_.d)("screenshot");if(u)Object(_.g)()}};'
              'if(d&&!d.complete)d.addEventListener("load",loaded,{once:true});else loaded()')


def _invitations(p):
    _audio_choice(p, "u")
    p.between('const wi=e=>{', ';let Ti=function(){',
              'const wi=window.__welinkInvitation.parse,nativeResolveInvitation=' + _NATIVE_RESOLVER)
    p.between('const as=e=>{', ',is=async e=>{', 'const as=wi')
    p.descriptor(2251899, 2252930, "schemaProcess", r'''async function({schema,willLogin}){
        const fields=wi(schema);
        if(!fields)return window.__welinkInvitation.failure();
        const route=schema.split(/[?#]/,1)[0];
        if(route.endsWith("/conference/joinconf"))return this.openJoinConfByLink({uriValues:fields,willLogin});
        if(route.endsWith("/page/link"))return this.joinConfByLink({confLink:schema,willLogin});
        return window.__welinkInvitation.failure();
    }''')
    p.descriptor(2252931, 2253572, "joinConfByLink", r'''async function({confLink,willLogin}){
        const fields=wi(confLink);
        if(!fields)return window.__welinkInvitation.failure();
        if(fields.meetingType==="8")return window.__welinkInvitation.failure("LINK_VARIANT_UNAVAILABLE");
        const {isUsgEnable}=Ur.getStore();
        if(!isUsgEnable&&!await Object(Da.c)())return window.__welinkInvitation.failure("ANONYMOUS_JOIN_DENIED");
        if(fields.joinType==="offline")return Sc({confLink});
        return !isUsgEnable&&willLogin?Ti.addToLoginedQueue(confLink):Sc({confLink});
    }''')
    p.descriptor(2253573, 2255436, "openJoinConfByLink", r'''async function({uriValues,willLogin}){
        const invitation=window.__welinkInvitation;
        const invite=invitation.publicLink(uriValues.meetingLink,uriValues);
        if(!invite)return invitation.failure();
        if(invite.meetingType==="8"||invite.channelType==="cdn")return invitation.failure("LINK_VARIANT_UNAVAILABLE");
        const resolved=await nativeResolveInvitation(invite);
        if(resolved.failure)return resolved.failure;
        if(resolved.response.result!==true)return invitation.failure("ISSUED_SITE_UNAVAILABLE");
        let name=typeof uriValues.name==="string"?uriValues.name.substring(0,64).replace(/(^\s+|[&"\\<>])/gi,""):"";
        if(!name)name=await xa()||window.require("os").userInfo().username;
        const issued=invitation.issued(resolved.response.recv_body,invite,name,resolved.requestURL);
        if(issued.failure)return issued.failure;
        const flag=(value,fallback)=>value==null?fallback:[true,1,"1","true"].includes(value);
        const preferences=$getState();
        return this.joinConfByLink({willLogin,confLink:invitation.signed({...issued.fields,
            isOpenMicDe:flag(uriValues.open_mic,preferences.isOpenMicDe===1),
            isOpenCameraDe:flag(uriValues.open_camera,preferences.isOpenCameraDe===1),
            audioConnectionSwitch:uriValues.audioConnectionSwitch})});
    }''')
    p.descriptor(2312397, 2313391, "newJoinConfByLink", r'''async function(link){
        const invitation=window.__welinkInvitation,fields=as(link);
        if(!fields)return invitation.failure();
        if(fields.meetingType==="8"||(!fields.site_url&&!fields.random&&fields.confId))
            return invitation.failure("LINK_VARIANT_UNAVAILABLE");
        let name=fields.user_name;
        if(!name)name=await xa()||window.require("os").userInfo().username;
        const preferences=$getState(),flag=(value,fallback)=>value==null?fallback:[true,1,"1","true"].includes(value);
        const microphone=flag(fields.isOpenMicDe,preferences.isOpenMicDe===1);
        const camera=flag(fields.isOpenCameraDe,preferences.isOpenCameraDe===1);
        try{await Object(Da.a)({meetingId:fields.conferenceID,audioConnectionSwitch:fields.audioConnectionSwitch,
            isOpenMicDe:microphone,isOpenCameraDe:camera});}
        catch(error){return invitation.failure(error.code||"AUDIO_CONNECTION_UNCONFIRMED");}
        return Pedestal.callMethod("method://private_conference/hwm/joinConfByLink",{
            ...invitation.nativeParams(fields,name),isopen_mic:microphone,isopen_cam:camera});
    }''')
    p.between('const Ba=async({confLink:e})=>{', ',xa=async()=>{', r'''const Ba=async({confLink})=>{
        const invitation=window.__welinkInvitation,invite=invitation.publicLink(confLink);
        if(!invite)return invitation.failure();
        if(Vr.getConfAndCallState().state){window.Toast({content:language.IN_CONFERENCE_NOW});
            return invitation.failure("CONFERENCE_BUSY");}
        if(invitation.usesLegacyXY(invite,window.$getState().meetingLoginUrl))
            return invitation.failure("LINK_VARIANT_UNAVAILABLE");
        const resolved=await nativeResolveInvitation(invite);
        if(resolved.failure)return resolved.failure;
        if(resolved.response.result!==true)return invitation.failure("ISSUED_SITE_UNAVAILABLE");
        const issued=invitation.issued(resolved.response.recv_body,invite,await xa(),resolved.requestURL);
        if(issued.failure)return issued.failure;
        const url=new URL(confLink),queryAt=url.hash.indexOf("?");
        const inner=new URLSearchParams(queryAt<0?"":url.hash.slice(queryAt+1));
        const audioOptions=[...url.searchParams.getAll("audioConnectionSwitch"),...inner.getAll("audioConnectionSwitch")];
        if(audioOptions.length>1&&audioOptions.some(value=>value!==audioOptions[0]))return invitation.failure();
        return rs.newJoinConfByLink(invitation.signed({...issued.fields,audioConnectionSwitch:audioOptions[0]}));
    }''')
    p.replace('8!==e.meetingType&&isNullOrEmpty(e.confId)?',
              '8!==e.meetingType&&(isNullOrEmpty(e.confId)||e.site_url&&e.random)?')
    p.replace('Lc.info("handleSchemaRequest param",Object(On.a)(e));', 'Lc.info("handleSchemaRequest");')
    p.replace('return Lc.info("handleSchemaRequest ret",t),{result:0}',
              'return t&&typeof t.result==="number"?t:window.__welinkInvitation.failure("JOIN_UNCONFIRMED")')
    p.replace('Ni.info("addToLoginedQueue",e);', 'Ni.info("addToLoginedQueue");')
    p.replace('Ni.info("addToLoginedQueue timeOut",e)', 'Ni.info("addToLoginedQueue timeOut")')
    p.replace('Lc.info("[func newJoinConfByLinkWithObjParam] joinConfByLink params:",e)',
              'Lc.info("[func newJoinConfByLinkWithObjParam] joinConfByLink")')

    p.replace('catch(e){qz.error("[func _joinConfAndCheckAudioSwitch] checkAudioConnectionSwitch error:",e)}n._joinConf()',
              'catch(e){return window.__welinkInvitation.failure(e.code||"AUDIO_CONNECTION_UNCONFIRMED")}return n._joinConf()')
    p.replace('return os.info("JoinConfByLink_XY"),await is(e)',
              'return window.__welinkInvitation.failure("LINK_VARIANT_UNAVAILABLE")')

def _dial(p):
    p.replace('if("wiseCloud"===o&&"darwin"!==process.platform){let t=await Pedestal.callMethod('
              '"method://private_conference/xy/startCall",e);if(Lc.info("handleXYStartCall ret:",t),'
              '"1"===t.pointCall)return{result:1}}',
              'if("wiseCloud"===o)return{result:1,param:{reason_code:"MEETING_PROVIDER_UNAVAILABLE",'
              'reason:"The legacy XY calling provider is not available in the native Linux meeting implementation"}};')
    for reason in ("NO_CALL_PERMISSION", "NO_CALL_PSTN", "NO_CALL_PSTN_PERSON"):
        before = 'window.uiToast({content:language.' + reason + '}),{result:0}'
        p.replace(before, 'window.uiToast({content:language.' + reason +
                  '}),{result:1,param:{reason_code:"' + reason + '"}}')
    p.replace('if(O?Tc({calleeNum:s,callerNum:f}):wc(e),',
              'const dialReply=await(O?Tc({calleeNum:s,callerNum:f,callRequestId:e.callRequestId}):wc(e));'
              'if(dialReply?.result!==0||dialReply.dialAccepted!==true)return dialReply??'
              '{result:1,param:{reason_code:"CALL_UNCONFIRMED"}};if(')
    tail = 'await Bo.add(c)}catch(e){Lc.error("[func handleStartCall], error: ",e)}}'
    p.replace(tail + '}', tail + 'return dialReply}')
    p.replace('"method://conference/startCall":', ''.join(
        '"method://conference/' + name + '":e=>Pedestal.callMethod('
        '"method://private_conference/hwm/' + name + '",e),'
        for name in ("getPendingCall", "cancelPendingCall")) + '"method://conference/startCall":')
    p.replace('rs.startCtdCall({caller_number:n,callee_number:t});',
              'rs.startCtdCall({caller_number:n,callee_number:t,callRequestId:e.callRequestId});'
              'if(o?.result===0&&o.dialAccepted!==true)return o;')
    p.replace('return Lc.info("start ctd call success"),o', 'return o')
    p.descriptor(2311519, 2311776, "startCtdCall", 'function(params){return Pedestal.callMethod('
                 '"method://private_conference/hwm/startCtdCall",params)}')
    p.replace('rs.startCall({calleeNum:t,isVideo:n,userInfo:u})',
              'rs.startCall({calleeNum:t,isVideo:n,userInfo:u,callRequestId:e.callRequestId})')
    p.replace('function({calleeNum:e,isVideo:t,userInfo:n}){os.info("startCall"',
              'function({calleeNum:e,isVideo:t,userInfo:n,callRequestId}){os.info("startCall"')
    p.replace('"method://private_conference/hwm/startCall",{calleeNum:e,isVideo:t,userInfo:n,restriction:d}',
              '"method://private_conference/hwm/startCall",{calleeNum:e,isVideo:t,userInfo:n,restriction:d,callRequestId}')


def _redial(patches):
    for name, parameter, args in (("keypad", "o", "{calleeNum:g,isVideo:o,calleeInfo:c}"),
                                  ("callRecord", "n", "{calleeNum:a,isVideo:n,calleeInfo:l}")):
        html = patches['plugin/callRecord/dist/' + name + '.html']
        entry = '<script defer="defer" src="./js/' + name + '.js"></script>'
        html.replace(entry, '<script src="../../../native/meeting_dial.js"></script>' + entry)
        source = patches['plugin/callRecord/dist/js/' + name + '.js']
        function = ('function({calleeNum:e,isVideo:t,calleeInfo:' + parameter + '}){Pedestal.callMethod('
                    '"method://conference/startCall",{calleeNum:e,isVideo:t,calleeInfo:' + parameter + '})}')
        source.replace('await ' + function + '(' + args + '),await Pedestal.callMethod('
                       '"method://private_callRecord/hideCallRecordPage")',
                       'if(!await window.__welinkStartDial(' + args + '))return;'
                       'await Pedestal.callMethod("method://private_callRecord/hideCallRecordPage")')
        if name == "callRecord":
            before = 'Jp.info("[func onStartCall], before startCall")'
            after = 'Jp.info("[func onStartCall], after startCall")'
            source.replace(before + ',' + function + '({calleeNum:i,isVideo:t,calleeInfo:a}),' + after,
                           before + ';if(!await window.__welinkStartDial({calleeNum:i,isVideo:t,calleeInfo:a}))return;' + after)


def install(app, require):
    """Install only into the assembler's copied, unmodified ordinary frontend."""
    app = Path(app)
    require(app.is_dir() and not app.is_symlink(), "Ordinary conference requires a copied app directory")
    require((app / "native/meeting_service.js").is_file(),
            "Install native meeting bridges before adapting the ordinary copied frontend")
    patches = {relative: _Patch(app, relative, require) for relative in BASES}
    _service(patches["plugin/conference/dist/js/hwmService.js"])
    _notes(patches["plugin/conference/dist/js/listenAndNote.js"])
    bundle = patches["plugin/conference/dist/js/bundle.js"]
    _invitations(bundle)
    _dial(bundle)
    _redial(patches)
    entry = '<script src="./js/bundle.js"></script>'
    patches["plugin/conference/dist/index.html"].replace(
        entry, '<script src="../../../native/meeting_invitation_uri.js"></script>' + entry)
    results = [(patch.path, patch.result()) for patch in patches.values()]
    for path, data in results:
        path.write_bytes(data)


def _audio_choice(p, helper):
    """The ordinary audio dialog returns withAudio/noAudio, not a mic toggle."""
    p.replace('"noAudio"===e?await Pedestal.callMethod("method://private_conference/hwm/setDisconnectAudio",{state:!0}):'
              'await Pedestal.callMethod("method://private_conference/hwm/setDisconnectAudio",{state:!1})',
              'if(e!=="noAudio"&&e!=="withAudio")throw Object.assign(Error("Audio selection was cancelled"),'
              '{code:"AUDIO_SELECTION_CANCELLED"});const reply=await Pedestal.callMethod('
              '"method://private_conference/hwm/setDisconnectAudio",{state:e==="noAudio"});'
              'if(reply?.result!==0)throw Object.assign(Error(reply?.param?.reason||"Audio connection was not confirmed"),'
              '{code:reply?.param?.reason_code||"AUDIO_CONNECTION_UNCONFIRMED"});return reply')
    p.replace('else await Pedestal.callMethod("method://private_conference/hwm/setDisconnectAudio",{state:!1})',
              'else await ' + helper + '("withAudio")')
