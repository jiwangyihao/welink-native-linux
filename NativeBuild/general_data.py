"""Narrow data/renderer adaptations for the pinned ordinary WeLink 7.59.1 input.

The input lock owns pristine bytes. These assertions deliberately cover functions,
not whole shared bundles: core/platform adaptations run before this installer.
No vendor bundle or prebuilt replacement is stored in this module.
"""
import json
import re


class Patch:
    def __init__(self, app, relative, require):
        self.path = app / relative
        self.require = require
        self.source = self.path.read_text(encoding="utf-8")

    def change(self, before, after, count=1):
        self.require(self.source.count(before) == count,
                     f"Unexpected ordinary data anchor in {self.path}: {before[:100]}")
        self.source = self.source.replace(before, after)

    def between(self, start, end, replacement):
        self.require(self.source.count(start) == 1 and self.source.count(end) == 1,
                     f"Unexpected ordinary data boundaries in {self.path}: {start}")
        begin, finish = self.source.index(start), self.source.index(end)
        self.require(begin < finish, f"Reversed ordinary data boundaries: {start}")
        self.source = self.source[:begin] + replacement + self.source[finish:]

    def save(self):
        self.path.write_text(self.source, encoding="utf-8")


# The ordinary registry is module-local, not window.instance. IDs are the actual
# exported consumers, including the existing content/card conversion and policy.
IM_MODULES = {
    "registry": 858607, "state": 54247, "convert": 837359,
    "constants": 877297, "storage": 923828, "ui": 940360,
    "content": 518404, "helpers": 613116, "parse": 399352,
    "paths": 819659, "send": 442257, "messagePolicy": 121954,
    "messageCard": 746070, "names": 978046, "ids": 324142,
    "html": 983849, "escape": 86562, "sensitive": 430860, "events": 55956,
}


CONTACT_CONSUMER = r'''545552:(e,t,n)=>{
"use strict";
n(53930)(t,"__esModule",{value:true});
const state=n(54247),directory=n(746775),workDirectory=n(872665),status=n(673190),
      constants=n(877297),batch=n(314571),robot=n(978046);
const log=window.getLogger("Utils")("userDetailCache");
const own=(value,key)=>Object.prototype.hasOwnProperty.call(value,key);
const hasAccount=row=>row&&typeof row==="object"&&!Array.isArray(row)&&
    own(row,"account")&&typeof row.account==="string"&&row.account.trim().length>0;
const workKey=id=>id.slice(id.includes("_")?id.indexOf("_")+1:1).toLowerCase();
const alias=row=>window.isRedblue&&typeof row.workId==="string"&&row.workId&&
    !row.account.includes(row.workId)&&!row.account.includes("@")?row.account.charAt(0)+row.workId:"";
t.default=new class{
    constructor(){this.pending=null}
    async saveStore(value){state.globalDispatch({type:"SET_USER_MAP",payload:value})}
    async getUserInfoByContact({userIds,isSaveStore=true,isRetryWordId=false,tenantid}){
        const started=Date.now();
        if(!window.isRedblue)tenantid=tenantid||state.$imState().loginConfig.tenantid;
        const stale=()=>!window.isRedblue&&tenantid!==state.$imState().loginConfig.tenantid;
        const primary=await directory.getContactListByAccountList({list:userIds});
        if(stale()){log.info("getUserInfoByContact tenantid change");return[]}
        const remaining=new Set(userIds),rows=[],cache=Object.create(null);
        let invalidCount=0,placeholderCount=0;
        const consume=(response,retry)=>{
            if(!Array.isArray(response))throw new TypeError("Invalid contact lookup response");
            response.forEach(row=>{
                if(row&&Object.prototype.toString.call(row)==="[object Object]"&&
                   Object.keys(row).length===0){++placeholderCount;return}
                if(!hasAccount(row)){++invalidCount;return}
                const contact={...row};
                delete contact.nick_name;
                rows.push(contact);
                cache[contact.account]={...contact,englishName:contact.personNameEn||contact.foreign_name,
                    shouldGetUserMap:false};
                remaining.delete(contact.account);
                const key=alias(contact);
                if(key)remaining.delete(key);
                if(retry&&typeof contact.workId==="string"&&contact.workId){
                    const workId=contact.workId.toLowerCase();
                    for(const id of remaining)if(workKey(id)===workId)remaining.delete(id);
                }
                if(robot.isRobotUser(contact)){
                    log.info("updateUserStatus BOT");
                    status.updateUserStatus({userAccount:contact.account,newState:constants.USERSTATE.ONLINE,
                        newStateDesc:"",clientType:0,localTime:100});
                }
            });
        };
        try{
            consume(primary,false);
            if(isRetryWordId&&remaining.size){
                const retry=await workDirectory.getContactListByAccountOrW3accountList({list:Array.from(remaining)});
                if(!stale())consume(retry,true);
            }
        }finally{
            if(invalidCount)log.error("getUserInfoByContact malformed records",{invalidCount});
            if(isSaveStore&&!stale()&&rows.length)await this.saveStore(cache);
        }
        if(stale()){log.info("getUserInfoByContact tenantid change");return[]}
        log.info("getUserInfoByContact outcomes",{requestedCount:userIds.length,returnedCount:primary.length,
            resolvedCount:rows.length,unresolvedCount:remaining.size,placeholderCount,invalidCount,
            duration:Date.now()-started});
        return rows;
    }
    getUsersDetail({userIds,shouldReturn=false,isSaveStore=true,isRetryWordId=false,tenantid}){
        if(!window.isRedblue)tenantid=tenantid||state.$imState().loginConfig.tenantid;
        if(userIds.length<100)return this.proxy(userIds,shouldReturn,isSaveStore,isRetryWordId,tenantid);
        if(this.pending){
            const next=()=>this.getUsersDetail({userIds,shouldReturn,isSaveStore,isRetryWordId,tenantid});
            return this.pending.then(next,next);
        }
        this.pending=this.proxy(userIds,shouldReturn,isSaveStore,isRetryWordId,tenantid)
            .finally(()=>{this.pending=null});
        return this.pending;
    }
    async proxy(userIds,shouldReturn=false,isSaveStore=true,isRetryWordId=false,tenantid=""){
        if(!userIds.length)return[];
        const {userMap,w3accountMap}=state.$imState().user,pending=new Set();
        for(const id of userIds){
            const account=w3accountMap[id]??id;
            if(account&&account!=="system"&&!userMap[account]?.account)pending.add(account);
        }
        if(!pending.size)return shouldReturn?userIds.map(id=>userMap[id]||userMap[w3accountMap[id]]):[];
        log.info("get userDetail start length=",pending.size);
        const started=Date.now(),resolved=new Map();
        for(const list of batch.splitByNum(Array.from(pending),500)){
            const rows=await this.getUserInfoByContact({userIds:list,isSaveStore,isRetryWordId,tenantid});
            if(shouldReturn)for(const row of rows)resolved.set(row.account,row);
        }
        log.info("get userDetail end request length=",userIds.length,"duration=",Date.now()-started);
        if(!shouldReturn)return[];
        const aliases=new Map(),workIds=new Map();
        const remember=(map,key,row)=>{
            if(!key)return;
            const previous=map.get(key);
            map.set(key,map.has(key)&&previous?.account!==row.account?null:row);
        };
        const canonical=new Map();
        for(const row of Object.values(state.$imState().user.userMap))
            if(hasAccount(row))canonical.set(row.account,row);
        for(const [account,row] of resolved)canonical.set(account,row);
        for(const row of canonical.values()){
            remember(aliases,alias(row),row);
            if(isRetryWordId&&typeof row.workId==="string"&&row.workId)
                remember(workIds,row.workId.toLowerCase(),row);
        }
        const currentAliases=state.$imState().user.w3accountMap,result=[];
        for(const id of userIds){
            const account=canonical.has(id)||aliases.get(id)===null?id:currentAliases[id]??id;
            const row=canonical.get(account)||aliases.get(account)||
                (isRetryWordId&&workIds.get(workKey(account)))||userMap[account];
            if(row)result.push(row);
        }
        return result;
    }
}}
'''

ALIAS_REDUCER = r'''case"SET_USER_MAP":{
    const users=e.userMap,aliases=e.w3accountMap,updates=t.payload,affected=new Set();
    const workAlias=row=>window.isRedblue&&row&&typeof row.account==="string"&&row.account&&
        typeof row.workId==="string"&&row.workId&&!row.account.includes(row.workId)&&
        !row.account.includes("@")?row.account.charAt(0)+row.workId:"";
    if(!isNullOrEmpty(updates))for(const key in updates)
        if(Object.prototype.hasOwnProperty.call(updates,key)){
            const previous=workAlias(users[key]);
            if(previous)affected.add(previous);
            let value=updates[key];
            if(key===window.$uuid)value=(0,s.deepClone)(value);
            if(key==="p_welinkathena")value={...value,workId:""};
            if(users[key])Object.assign(users[key],value);else users[key]=value;
            const current=workAlias(users[key]);
            if(current)affected.add(current);
        }
    if(affected.size){
        const owners=new Map();
        for(const key in users)if(Object.prototype.hasOwnProperty.call(users,key)){
            const row=users[key],workId=workAlias(row);
            if(workId&&affected.has(workId))
                owners.set(workId,!owners.has(workId)||owners.get(workId)===row.account?row.account:null);
        }
        for(const workId of affected){
            const owner=owners.get(workId);
            if(owner&&!users[workId]?.account)aliases[workId]=owner;
            else delete aliases[workId];
        }
    }
    break;
}'''


def _adapt_unread_sync(p):
    # The older provider has ordinary unread data but no authoritative manual
    # marker collection. Missing marker data must not abort ordinary sync or
    # erase already known manual state; an explicit collection stays authoritative.
    p.change('const a=null==n?void 0:n.unReadChat,i=(0,N.default)(a).call(a,e=>e.senderAccount||e.groupId),'
             'o={},s=[];null==n||(0,O.default)(e=n.markedUnReadChat).call(e,e=>{',
             'if(!n||n.result!==0||!Array.isArray(n.unReadChat))'
             'throw new Error("Unread synchronization response unavailable");'
             'const a=n.unReadChat,i=(0,N.default)(a).call(a,e=>e.senderAccount||e.groupId),'
             'o={},s=[],nativeMarkedUnreadKnown=Array.isArray(n.markedUnReadChat);'
             'if(!nativeMarkedUnreadKnown&&n.markedUnReadChat!==void 0)'
             'throw new TypeError("Invalid manual unread marker collection");'
             'nativeMarkedUnreadKnown&&(0,O.default)(e=n.markedUnReadChat).call(e,e=>{')
    p.change('let h=e[n]||0;window.isRedblue&&g.rcType===k.IDefine.CHATTYPE.EMAIL_NOTIFY',
             'let h=e[n]||0;if(!nativeMarkedUnreadKnown&&g.isMarkUnread)h=Math.max(h,1);'
             'window.isRedblue&&g.rcType===k.IDefine.CHATTYPE.EMAIL_NOTIFY')
    p.change('const _=o[n]||!1;if((0,j.$imState)().session.current.rcId===g.rcId&&h&&Ut(h,!0)',
             'const _=nativeMarkedUnreadKnown?o[n]||!1:!!g.isMarkUnread;'
             'if((0,j.$imState)().session.current.rcId===g.rcId&&h&&Ut(h,!0)')


def install_im(app, require):
    p = Patch(app, "plugin/im/dist/static/js/common.js", require)
    # The contact provider still returns {} placeholders, not positional identities.
    p.change('if(!window.isRedblue&&l.length>0){const e=(0,s.default)(l).call(l,e=>"2"===e.isExternal);',
             'if(!Array.isArray(l))throw new TypeError("Invalid contact account-list response");'
             'if(!window.isRedblue&&l.length>0){const e=(0,s.default)(l).call(l,'
             'e=>e&&typeof e.account==="string"&&e.account&&"2"===e.isExternal);')
    p.change('E=(0,a.default)(l).call(l,t=>t.account===e.account);',
             'E=(0,a.default)(l).call(l,t=>t&&t.account===e.account);')
    p.change('const e=u(t,50);(0,i.default)(e).call(e,e=>{n(e)})',
             'await Promise.all(u(t,50).map(e=>n(e)))')
    p.change('return await window.Pedestal.callMethod("method://contact/getContactByNewWorkId",'
             '{list:t,uuid:(0,a.default)().toString(),entry:n})||[]',
             'const result=await window.Pedestal.callMethod("method://contact/getContactByNewWorkId",'
             '{list:t,uuid:(0,a.default)().toString(),entry:n});'
             'if(!Array.isArray(result))throw new TypeError("Invalid contact work-ID response");return result')
    p.between('545552:(e,t,n)=>{', ',258413:(e,t,n)=>{', CONTACT_CONSUMER.rstrip())
    p.between('case"SET_USER_MAP":{', 'case"UPSET_USERINFO":', ALIAS_REDUCER)
    require(p.source.count('t.imStore={state:{}};') == 1, "Ordinary IM must keep its real snapshot")
    p.change('t.initImStore=()=>{r.imStore.state=(0,r.$imState)(),'
             '(0,r.getReduxStore)().subscribe(()=>{r.imStore.state=(0,r.$imState)()})}',
             'let nativeStore,nativeUnsubscribe;t.initImStore=()=>{const store=(0,r.getReduxStore)();'
             'r.imStore.state=(0,r.$imState)();if(nativeStore!==store){nativeUnsubscribe&&nativeUnsubscribe();'
             'nativeUnsubscribe=store.subscribe(()=>{r.imStore.state=(0,r.$imState)()});nativeStore=store}}')
    # 493275 already returns COPY_FILE_STATUS, unlike HIT's void helper. Preserve
    # that UI contract; callers publishing a path must explicitly demand success.
    p.change('return{code:r.code};let i=await o.default.getNativetools().copyFileByStream({src:e,dest:t});',
             'return{code:r.code,cause:r};let i=await o.default.getNativetools().copyFileByStream({src:e,dest:t});')
    p.change('return 0===(null==i?void 0:i.result)?{code:l.COPY_FILE_STATUS.SUCCESS}',
             'return i&&typeof i==="object"&&!Array.isArray(i)&&i.result===0?{code:l.COPY_FILE_STATUS.SUCCESS}')
    p.change('{code:l.COPY_FILE_STATUS.NATIVE_COPY_FAIL}}}t.handleCopyFile=',
             '{code:l.COPY_FILE_STATUS.NATIVE_COPY_FAIL,cause:r,nativeResponse:i}}}'
             't.copyFileOrThrow=async(e,t)=>{const result=await u(e,t);'
             'if(result.code!==l.COPY_FILE_STATUS.SUCCESS){const error=new Error("copyFileByStream failed: "+result.code+'
             '(result.cause?"; fs-extra copy: "+result.cause.message:""));'
             'error.cause=result.cause;error.nativeResponse=result.nativeResponse;throw error}return result};'
             't.handleCopyFile=')
    for before, after, count in (
        ('return(0,i.copyFile)(e,t)', 'return(0,i.copyFileOrThrow)(e,t)', 1),
        ('await(0,P.copyFile)(e,q.join(', 'await(0,P.copyFileOrThrow)(e,q.join(', 1),
        ('u.push((0,x.copyFile)(t,n))', 'u.push((0,x.copyFileOrThrow)(t,n))', 1),
        ('await(0,x.copyFile)(n.path,S)', 'await(0,x.copyFileOrThrow)(n.path,S)', 1),
        ('await(0,y.copyFile)(L,r)', 'await(0,y.copyFileOrThrow)(L,r)', 1),
    ):
        p.change(before, after, count)
    p.change('const{total_num:n,cur_num:r,file_stream:i}=e.param;'
             'D.info(`saveZipData decompress total_num:${n}, cur_num:${r}`)',
             'if(e.param.end_of_archive===true){L&&(await L,L=null);Y({payload:{progress:100}});'
             'return void(0,o.default)(K,1e3*U.doneTime,{filePath:t})}'
             'const{total_num:n,cur_num:r,file_stream:i}=e.param;'
             'D.info(`saveZipData decompress total_num:${n}, cur_num:${r}`)')
    p.change('catch(e){L=null,await Q({filePath:t}),D.error("saveZipData error:",e)}',
             'catch(e){L=null;await Q({filePath:t});D.error("saveZipData error:",e);return}')
    p.change('return D.error("saveZipData decompress openZipFile zip failed"),void Q({filePath:t})',
             'return D.error("saveZipData decompress openZipFile zip failed"),void await Q({filePath:t})')
    p.change('s=e=>e&&i().statSync(e)||{}', 's=(e,t)=>e?i().statSync(e,t):{}')
    p.change('try{const{mtimeMs:e=0}=(0,yi.q5)(t);n=e}',
             'try{const info=(0,yi.q5)(t,{throwIfNoEntry:false});'
             'if(info)n=info.mtimeMs;else{wi[e]=1;t=""}}')
    p.change('m&&await ln(m);', 'm&&"0"!==m?await ln(m):await(0,Ye.initSessionGroup)();')
    p.change('return U.error(`getCustomGroupingConversationsByPage error list: ${r.join(",")}`),',
             'return r.length&&U.error(`getCustomGroupingConversationsByPage error list: ${r.join(",")}`),')
    p.change('Et.error(`loadRecentSessionGroupChange error list: ${e.join(",")}`),',
             'e.length&&Et.error(`loadRecentSessionGroupChange error list: ${e.join(",")}`),')
    p.change('const{changeRelation:o=[],lastSyncTime:s=r}=i.data||{},l=0===Number(r)?o:X(a,o,"emojiId"),c=[],u=[];',
             'if(null==i.data||!Object.prototype.hasOwnProperty.call(i.data,"changeRelation"))'
             'return void W.default.getApi().syncAllGlobalDispatch({type:"REPLACE_EMOJI_MAP",payload:{'
             'categoryId:U.CUSTOM_EMOJI_TYPE,list:te({categoryId:U.CUSTOM_EMOJI_TYPE,appendEmojis:a})}});'
             'if(!Array.isArray(i.data.changeRelation))return Q.error("syncCustomEmojis invalid changeRelation"),'
             'void W.default.getApi().syncAllGlobalDispatch({type:"REPLACE_EMOJI_MAP",payload:{'
             'categoryId:U.CUSTOM_EMOJI_TYPE,list:te({categoryId:U.CUSTOM_EMOJI_TYPE,appendEmojis:a})}});'
             'const{changeRelation:o,lastSyncTime:s=r}=i.data,l=0===Number(r)?o:X(a,o,"emojiId"),c=[],u=[];')
    p.change('c.length){await $.default.getDB().addCustomEmojiList(c),await '
             '$.default.getDB().addUserKeyValue({key:C.CUSTOM_EMOJI_TIMESTAMP,value:s.toString()});'
             'const e=te({categoryId:U.CUSTOM_EMOJI_TYPE,appendEmojis:c});'
             'W.default.getApi().syncAllGlobalDispatch({type:"REPLACE_EMOJI_MAP",payload:{'
             'categoryId:U.CUSTOM_EMOJI_TYPE,list:e}})}else W.default.getApi().syncAllGlobalDispatch('
             '{type:"REPLACE_EMOJI_MAP",payload:{categoryId:U.CUSTOM_EMOJI_TYPE,list:[]}}),'
             'Q.error("syncCustomEmojis error",i);await $.default.getDB().addUserKeyValue('
             '{key:C.CUSTOM_EMOJI_TIMESTAMP,value:s.toString()});'
             'const d=c.length||u.length?te({categoryId:U.CUSTOM_EMOJI_TYPE,appendEmojis:c,deleteEmojiIds:u}):[];',
             'c.length)await $.default.getDB().addCustomEmojiList(c);'
             'await $.default.getDB().addUserKeyValue({key:C.CUSTOM_EMOJI_TIMESTAMP,value:s.toString()});'
             'const d=0===Number(r)?c:te({categoryId:U.CUSTOM_EMOJI_TYPE,appendEmojis:c,deleteEmojiIds:u});')
    tcp = ('const u=["tcpping"];r&&u.push(`-count ${r}`),u.push(t),u.push(n.toString()),'
           'o.exec(u.join(" "),(e,r,i)=>{(0,a.default)(()=>{delete l[c]},15e3),'
           'e?s.error("tcpping exec error:",e):(s.info(`tcpping url:${t}, port:${n} result:`,r),'
           'i&&s.error("tcpping stderr:",e))})')
    p.change(tcp, 'if(process.platform==="linux"){const net=window.require("net"),results=[];'
             '(async()=>{try{for(let x=0;x<Math.max(1,Number(r)||3);x++){const started=Date.now();'
             'await new Promise((resolve,reject)=>{const socket=net.createConnection({host:t,port:Number(n)||443});'
             'socket.setTimeout(3000);socket.once("connect",()=>{results.push(`${Date.now()-started}ms`);'
             'socket.destroy();resolve()});socket.once("timeout",()=>{socket.destroy();reject(new Error("timeout"))});'
             'socket.once("error",error=>{socket.destroy();reject(error)})})}'
             's.info(`tcpping url:${t}, port:${n} result:`,results.join(", "))}'
             'catch(error){s.error("tcpping exec error:",error)}'
             'finally{(0,a.default)(()=>{delete l[c]},15000)}})();return}' + tcp)
    p.change('let d;t.tcppingImLoginTiming=()=>{d=(0,a.default)(()=>{s.info("im login timeout 15s"),u()},15e3)};'
             't.clearPspingImLoginTiming=()=>{d&&clearTimeout(d)}',
             'let d;t.tcppingImLoginTiming=()=>{if(d&&(clearTimeout(d),d=void 0),!(0,i.$imState)().global?.isOnline)'
             'd=(0,a.default)(()=>{d=void 0;s.info("im login timeout 15s");u()},15e3)};'
             't.clearPspingImLoginTiming=()=>{d&&(clearTimeout(d),d=void 0)}')
    p.change('async function st(e){if(!e)return;',
             'let nativeLoginSequence=0;async function st(e){if(!e)return;const sequence=++nativeLoginSequence;')
    p.change('}if(tt.info(`loginStateChange $imState()',
             '}if(e.login_status===G.AccessStatus.LoginSuccess){'
             'const nativeDbResult=await be.default.getDB().initSQLitePrivateDB({account:e.uuid,info:"imDBInit"});'
             'if(sequence!==nativeLoginSequence)return;'
             'if(nativeDbResult.result!==0)throw new Error("IM private database initialization failed: "+nativeDbResult.result);'
             '}tt.info(`loginStateChange $imState()')
    p.change(',await be.default.getDB().initSQLitePrivateDB({account:e.uuid,info:"imDBInit"}),'
             'e.login_status===G.AccessStatus.LoginSuccess&&window.Pedestal.callMethod(',
             ';if(e.login_status===G.AccessStatus.LoginSuccess){window.Pedestal.callMethod(')
    p.change('at(e.middle_ground_token),it(e.middle_ground_onebox_cookie),window.dispatchEvent(new Event("umServerNotLogin")),(0,w.blueImLogin)(e),n!==e.login_status)',
             'at(e.middle_ground_token),it(e.middle_ground_onebox_cookie)}'
             'window.dispatchEvent(new Event("umServerNotLogin"));(0,w.blueImLogin)(e);if(n!==e.login_status)')
    p.change('const{rcId:n,rcType:r}=e,a=(0,W.default)(r)?',
             'const{rcId:n,rcType:r}=e;if(r!==0&&r!==1)return{rcId:n,isSyncEmojiReply:false};const a=(0,W.default)(r)?')
    p.change('const o=(0,N.getBoxRcIdByGroupId)((0,g.$imState)().officialAccount.detailMap[e.serviceNodeId].groupId);'
             '"1"!==n.isVip&&k(o,e.messageId),(0,R.globalDispatchOfficial)({type:"DELETE_BOX_MESSAGE_BY_MSGID",payload:{boxRcId:o,msgId:e.messageId}})',
             'const detail=(0,g.$imState)().officialAccount.detailMap[e.serviceNodeId],'
             'o=detail?(0,N.getBoxRcIdByGroupId)(detail.groupId):null;'
             'o&&"1"!==(n?.isVip??detail?.isVip)&&k(o,e.messageId),'
             'o&&(0,R.globalDispatchOfficial)({type:"DELETE_BOX_MESSAGE_BY_MSGID",payload:{boxRcId:o,msgId:e.messageId}})')
    p.change('const t=(0,g.$imState)().officialAccount.boxRcIdMap[e];let n=0;for(let e=0;e<t.length;e++)'
             'n+=(0,u.default)((0,g.$imState)().session)[t[e]].unReadCount||0;',
             'const t=(0,g.$imState)().officialAccount.boxRcIdMap[e]||[];let n=0;for(let e=0;e<t.length;e++)'
             'n+=(0,u.default)((0,g.$imState)().session)[t[e]]?.unReadCount||0;')
    _adapt_unread_sync(p)
    p.save()

    p = Patch(app, "plugin/im/dist/static/js/im.js", require)
    p.change('t.default=function(){o.default.getInstance("tupConfig").init(),(0,r.initPlugin)()}',
             't.default=function(){const ready=o.default.getInstance("tupConfig").init();(0,r.initPlugin)();return ready}')
    p.change('initIM:async()=>{(0,r.default)(),(0,d.registerEvent)()}',
             'initIM:async()=>{if(process.platform==="linux")(0,s.initImStore)();'
             'const ready=(0,r.default)();(0,d.registerEvent)();if(process.platform==="linux")return ready}')
    p.change('const{value:M}=await F.default.getDB().queryUserKeyValue({key:K.SESSION_GROUP_SYNC_TIME});M||(0,V.initSessionGroup)(),', '')
    # There is no pipeline.start in ordinary 36082/643727: send/call already use
    # Pedestal directly. Installing HIT's startup call would invoke a missing API.
    request = re.compile(r'this\.request\((this\.(?:imManager|tupAdapter)\.BuildAndSend\()')
    p.source, count = request.subn(r'this.request(()=>\1', p.source)
    require(count == 184, f"Unexpected ordinary deferred IM request count: {count}")
    p.change('Request(e){return this.jsCallback.set(e)}',
             'static NativeReadiness(){if(!p.nativeReadiness){const path=window.require("path");'
             'p.nativeReadiness=window.require(path.join(process.resourcesPath,"app/native/im_readiness")).createImReadiness('
             '{window,makePromise:i(307436).PromiseObject,getStore:()=>i(858607).default.hasInstance("imStore")?'
             'i(858607).default.getInstance("imStore"):null})}return p.nativeReadiness}'
             'Initialize(start){return p.NativeReadiness().initialize(start)}'
             'Request(send){if(process.platform!=="linux")return this.jsCallback.set(send());'
             'return p.NativeReadiness().request(()=>i(858607).default.getInstance("tupConfig").init(),()=>this.jsCallback.set(send()))}')
    p.change('static async LoadLibrary(e,t,i){const a=window.require(e);',
             'static async LoadLibrary(e,t,logPath){'
             'if(process.platform==="linux"){const path=window.require("path"),appRoot=path.join(process.resourcesPath,"app"),'
             'ffiRuntime=window.require(path.join(appRoot,"native/ffi"));p.NativeReadiness().bindRuntime(ffiRuntime);'
             'window.require(path.join(appRoot,"native/im_adapter")).installImAdapter({ffiRuntime,Pedestal:window.Pedestal,appRoot,'
             'getState:()=>i(54247).$imState(),moduleIds:' + json.dumps(IM_MODULES, separators=(",", ":")) + '})}'
             'const a=window.require(e);')
    p.change('i&&p.imLib.SetLog(i),p.imLib.RegistCallBack(', 'logPath&&p.imLib.SetLog(logPath),p.imLib.RegistCallBack(')
    p.change('Shutdown(){return p.imLib?p.imLib.Shutdown():l.IMERROR.FAILED}',
             'Shutdown(){if(process.platform==="linux")p.NativeReadiness().stop();return p.imLib?p.imLib.Shutdown():l.IMERROR.FAILED}')
    p.change('i({code:-1,msg:"DLL load error"})',
             'i(process.platform==="linux"?{...e,code:e.ret,msg:"IM SendMsg admission failed"}:{code:-1,msg:"DLL load error"})')
    p.change('async init(){const{ffiPath:e}=await n.default.getEnvInfo();'
             'this.tupIm.LoadLibrary(`${window.Pedestal.logRootPath}/imNew/tup/`,this.imDllPath,e);',
             'init(){const start=async check=>{const{ffiPath:e}=await n.default.getEnvInfo();if(check)check();'
             'const result=this.tupIm.LoadLibrary(`${window.Pedestal.logRootPath}/imNew/tup/`,this.imDllPath,e);'
             'if(check){const receipt=await result;if(receipt.result!==0)throw receipt;check()}')
    p.change('this.tupImNotify.register(),this.tupAdapterNotify.register()}}t.default=d,',
             'this.tupImNotify.register(),this.tupAdapterNotify.register()};'
             'return process.platform==="linux"?this.tupIm.imManager.Initialize(start):start()}}t.default=d,')
    p.save()
    p = Patch(app, "plugin/im/dist/static/js/2089.js", require)
    # The editor still published the destination after an unsuccessful receipt.
    # Batch-save consumers in this chunk inspect .code and keep that contract.
    for before, after in (
        ('await(0,b.copyFile)(e,l)', 'await(0,b.copyFileOrThrow)(e,l)'),
        ('await(0,b.copyFile)(e,a)', 'await(0,b.copyFileOrThrow)(e,a)'),
        ('(0,b.copyFile)(e,t)}return a', 'await(0,b.copyFileOrThrow)(e,t)}return a'),
        ('await(0,b.copyFile)(a,n)', 'await(0,b.copyFileOrThrow)(a,n)'),
        ('await(0,d.copyFile)(e,e.replace(".png","_Err.png"))',
         'await(0,d.copyFileOrThrow)(e,e.replace(".png","_Err.png"))'),
    ):
        p.change(before, after)
    p.save()


CONTACT_LOADER = '''function loadContactLibrary() {
    if (process.platform !== "linux") return nativeOriginalContactLoader.apply(this, arguments);
    if (tupLib) return tupLib;
    tupLib = (0, _publicFunc.getEnvInfo)().then(function(env) {
        const ffi = window.require(env.ffiPath);
        const native = window.require(path.join(process.resourcesPath, "app/native/ffi"));
        const lib = native.createLibrary(contactPath, {
            SqliteRecvMsgImport: ["void", ["string"]],
            ContactPluginSetLogPath: ["void", ["string"]],
            SqliteServiceStartup: ["int", ["pointer"]],
            GabSqliteQueryAll: ["void", ["string", "pointer"]],
            GabSqliteExec: ["void", ["string", "pointer"]],
            GabSqliteQueryAllWithKey: ["void", ["string", "pointer", "string"]],
            GabSqliteExecWithKey: ["void", ["string", "pointer", "string"]]
        }, {}, ffi);
        if (!window.DbMsgCallback) window.DbMsgCallback = ffi.Callback("void", ["string"], function(msg) {
            window.notifyJsTupDBCallback(msg);
        });
        lib._ffi = ffi;
        lib.ContactPluginSetLogPath(path.join(Pedestal.logRootPath, "/contact/"));
        const status = lib.SqliteServiceStartup(window.DbMsgCallback);
        if (status !== 0) throw new Error("Native contact startup failed (" + status + ")");
        tupLib = lib;
        return lib;
    }).catch(function(error) { tupLib = null; throw error; });
    return tupLib;
}'''

AVATAR_RESULT = '''async function _dealDownloadAsAvatarResult(data){
    if(data&&!data.param&&["no-url","cached","cross-instance"].includes(data.avatarRequestSkipped))return;
    if(!data||!data.param||data.param.ret!==0||!data.param.rsp_body){
        const error=new Error("Avatar request failed");error.nativeResponse=data;throw error;
    }
    const body=data.param.rsp_body,headers=body.header;
    headers.forEach(header=>{header.name=header.name.toLowerCase()});
    const requestId=(headers.query({name:"x-request-id"})||{value:""}).value;
    const account=(headers.query({name:"id"})||{value:""}).value||data.account;
    if(body.rsp_code!==contactConstant.AS_AVATAR_RESP_CODE.SUCCESS){
        avatarDownFailed(data,requestId,account);return;
    }
    const self=window.contactState().myInfo.account;
    const temporary=await contactAppService.getTempAvatarPath(self);
    const filename=account+"_timestamp_0.png",source=getAvatarRealPath(temporary,filename);
    const tag=headers.query({name:"etag"});
    let complete=window.isRedblue;
    if(tag){
        complete=await getImgCheckSum(source)===tag.value.replaceAll('"',"");
        if(!complete){
            if(fs.existsSync(source))fs.unlinkSync(source);
            throw new Error("Avatar checksum mismatch");
        }
    }
    if(!complete)throw new Error("Avatar response has no checksum");
    const directory=await contactAppService.getAvatarPath(self);
    const target=getAvatarRealPath(directory,filename);
    await contactAppService.copyFile(source,target,true);
    if(!(await fs.promises.stat(target)).isFile())throw new Error("Avatar copy did not produce a file");
    updateAvatarMap({[account]:getAvatarRealPath(directory,filename,"?temp="+Date.now())},true);
    await checkSamePersonAvatarExcept(directory,account,filename);
}'''


def install_contact(app, require):
    directory = app / "plugin/contact/dist/js"
    enum = 'CNO_33:{DEFINE:"method://contact/syncGabZipFile",FUNC_DESC:"(**)",SERVER:""}'
    enum_count = 0
    for filename in sorted(directory.glob("*.js")):
        p = Patch(app, filename.relative_to(app), require)
        if enum in p.source:
            p.change(enum, '...("linux"===process.platform?{}:{' + enum + '})')
            p.save()
            enum_count += 1
    require(enum_count == 9, f"Unexpected ordinary contact ZIP enumerations: {enum_count}")
    p = Patch(app, "plugin/contact/dist/js/994.chunk.js", require)
    p.change('window.coreOsApi.setOsEnvPath(path.resolve(prefixPath,"./contact"))',
             '"linux"!==process.platform&&window.coreOsApi.setOsEnvPath(path.resolve(prefixPath,"./contact"))')
    start, end = '{key:"loadLibrary",value:', '},{key:"sendTupMsg",value:'
    require(p.source.count(start) == 1 and p.source.count(end) == 1, "Ordinary contact loader boundaries")
    begin, finish = p.source.index(start), p.source.index(end)
    original = p.source[begin+len(start):finish]
    # Keep the exact upstream non-Linux implementation; Linux exposes only the
    # seven implemented APIs and retains the callback/FFI/library ownership.
    p.between(start, end, start + '(function(){const nativeOriginalContactLoader=' + original + ';return ' + CONTACT_LOADER + '})()')
    # ZIP import was disabled by the original native ABI, not replaced by success.
    for before, after in (
        ('},{key:"gabReadZipFile",value:function(path,pwd,version,cb){_dllManager.default.gabReadZipFile(path,pwd,version,cb)}},{key:"handleTupCallback"',
         '},...("linux"===process.platform?[]:[{key:"gabReadZipFile",value:function(path,pwd,version,cb){_dllManager.default.gabReadZipFile(path,pwd,version,cb)}}]),{key:"handleTupCallback"'),
        ('},{key:"gabReadZipFile",value:(_gabReadZipFile=', '},...("linux"===process.platform?[]:[{key:"gabReadZipFile",value:(_gabReadZipFile='),
        ('return _gabReadZipFile.apply(this,arguments)})},{key:"gabSqlExec"', 'return _gabReadZipFile.apply(this,arguments)})}]),{key:"gabSqlExec"'),
        ('},{key:"gabReadZipFile",value:function(path,pwd,version,cb){_DBProtocol.default.gabReadZipFile(path,pwd,version,cb)}}]',
         '},...("linux"===process.platform?[]:[{key:"gabReadZipFile",value:function(path,pwd,version,cb){_DBProtocol.default.gabReadZipFile(path,pwd,version,cb)}}])]'),
        ('exports.gabReadZipFile=function(){', 'exports.gabReadZipFile="linux"===process.platform?void 0:function(){'),
        ('"method://contact/syncGabZipFile":function(_ref20){var path=_ref20.path,password=_ref20.password,version=_ref20.version;return contactCoreDb.gabReadZipFile(path,password,version,function(_ret,_cur,_total){})}',
         '...("linux"===process.platform?{}:{"method://contact/syncGabZipFile":function(_ref20){var path=_ref20.path,password=_ref20.password,version=_ref20.version;return contactCoreDb.gabReadZipFile(path,password,version,function(_ret,_cur,_total){})}})'),
    ):
        p.change(before, after)
    p.change('logger.info("searchAvatar-1.2",handleAccountPrint(account),apiEntry,uuid,avatarServerUrl),_context.a(2);',
             'logger.info("searchAvatar-1.2",handleAccountPrint(account),apiEntry,uuid,avatarServerUrl),'
             '_context.a(2,{account,avatarRequestSkipped:"no-url"});')
    p.change('if(!(0,_util.isCrossInstance)(account)){_context.n=4;break}return _context.a(2);',
             'if(!(0,_util.isCrossInstance)(account)){_context.n=4;break}return _context.a(2,{account,avatarRequestSkipped:"cross-instance"});')
    p.change('new Promise(function(resolve){var downAvatarTimeout=', 'new Promise(function(resolve,reject){var downAvatarTimeout=')
    p.change('.concat(uuid)),resolve()},35e3);contactAppService.getNodeFs().stat(',
             '.concat(uuid)),reject(Object.assign(new Error("Avatar request timed out"),{code:"ETIMEDOUT"}))},35e3);contactAppService.getNodeFs().stat(')
    p.change('contactAppService.getNodeFs().stat(newestFullNameMain,function(err,stats){',
             'contactAppService.getNodeFs().stat(newestFullNameMain,function(err,stats){'
             'if(err&&err.code!=="ENOENT"){clearTimeout(downAvatarTimeout);reject(err);return}')
    p.change('resolve({accont:handleAccountPrint(account),localHas:!0});var tempPath=',
             'resolve({account,localHas:true,avatarRequestSkipped:"cached"});var tempPath=')
    p.change('resultCallback:function(data){return resolve(data)},avatarUrl:avatarServerUrl,',
             'resultCallback:function(data){clearTimeout(downAvatarTimeout);return resolve(data)},avatarUrl:avatarServerUrl,')
    p.change('clearTimeout(downAvatarTimeout),fail&&resolve({accont:handleAccountPrint(account)})})',
             'fail&&(clearTimeout(downAvatarTimeout),resolve({account,param:{ret:result}}))},'
             'function(error){clearTimeout(downAvatarTimeout);reject(error)})')
    p.change('logger.error("searchAvatar-4 errorInfo:",_t);case 6:',
             'logger.error("searchAvatar-4 errorInfo:",_t);throw _t;case 6:')
    p.change('new Promise(function(resolve){(0,_plugMethods.searchAvatar)(param).then(function(res){'
             'logger.debug("conductDownloadAvatar end download account=".concat(param.account,", res="),res),'
             'dealDownloadAsAvatarResult(res),resolve(res||{})})})',
             '(0,_plugMethods.searchAvatar)(param).then(async function(res){'
             'logger.debug("conductDownloadAvatar end download account=".concat(param.account,", res="),res);'
             'await dealDownloadAsAvatarResult(res);return res||{}})')
    p.change('new Promise(function(resolve){logger.info("downloadAsAvatar_step3, begin to ",',
             'new Promise(function(resolve,reject){logger.info("downloadAsAvatar_step3, begin to ",')
    p.change('var timer=setTimeout(function(){return resolve(!0)},15e3);contactDownAvatar(',
             'var timer=setTimeout(function(){reject(Object.assign(new Error("Avatar download timed out"),{code:"ETIMEDOUT"}))},15e3);contactDownAvatar(')
    p.change('setTimeout(function(){resolve(!0)},100)})})}function dealDownloadAsAvatarResult(',
             'setTimeout(function(){resolve(!0)},100)},function(error){clearTimeout(timer);reject(error)})})}function dealDownloadAsAvatarResult(')
    p.change('notAvatarList.push(account))}):inDownloadedAvatarMap.delete(account)',
             'notAvatarList.push(account))},function(error){inDownloadedAvatarMap.delete(account);logger.error("conductDownloadAvatar",error)}):inDownloadedAvatarMap.delete(account)')
    p.between('function _dealDownloadAsAvatarResult(){', 'function avatarDownFailed(data,requestId,currAccount){', AVATAR_RESULT)
    p.between('checkLocalAvatarPath=function(){', 'function getCloudAvatarSrc(userMap,account){',
              '''checkLocalAvatarPath=async function(account){
    const state=contactState(),self=state&&state.login&&state.login.account||"";
    const directory=await contactAppService.getAvatarPath(self),file=directory+account+"_timestamp_0.png";
    try{return(await fs.promises.stat(file)).isFile()?file:""}
    catch(error){if(error.code==="ENOENT")return "";throw error}
};''')
    p.save()


def install_search(app, require):
    # The addon is imported before render, even when local FTS is disabled.
    # Bind the Linux provider without changing feature gates or show handlers.
    p = Patch(app, "plugin/globalSearch/dist/js/app.js", require)
    p.change('r=o.resolve(i,"./searchAdapter.node");var c=window.require(r)',
             'r=process.platform==="linux"?o.join(process.resourcesPath,"app/native/search_adapter")'
             ':o.resolve(i,"./searchAdapter.node");var c=window.require(r)')
    p.save()


# Exact suit-ui expression, including relationships between the selected nodes.
THEME = re.compile(
    r'"win32"===process\.platform,([a-zA-Z_$][\w$]*)=([a-zA-Z_$][\w$]*)\?"\.suit-head-win":"\.suit-head-mac",'
    r'([a-zA-Z_$][\w$]*)=document\.querySelector\(\1\),([a-zA-Z_$][\w$]*)=\2\?'
    r'(?:null==\3\?void 0:|null===\3\|\|void 0===\3\?void 0:)\3\.children\[0\]:'
    r'(?:null==\3\?void 0:|null===\3\|\|void 0===\3\?void 0:)\3\.children\[1\],'
    r'([a-zA-Z_$][\w$]*)=\((?:null==\4\?void 0:|null===\4\|\|void 0===\4\?void 0:)\4\.children\[0\]\)'
    r'\?\4\.children\[0\]:\4;([a-zA-Z_$][\w$]*)&&\(\5\.style\.color="#fff"\)')


def install_repairs(app, require):
    for filename, platform, links in (("3421.js", "i", "o"), ("MessagePositionCardComp.chunk.js", "s", "n")):
        p = Patch(app, "plugin/im/dist/static/js/" + filename, require)
        p.change(f'if((0,{platform}.isMac)())return void(0,{links}.openMessageLink)(e);',
                 f'if("linux"===process.platform||(0,{platform}.isMac)())return void(0,{links}.openMessageLink)(e);')
        p.save()
    p = Patch(app, "plugin/previewPicture/dist/js/bundle.js", require)
    p.change('external_electron_namespaceObject.clipboard.write({html:_html}),Pedestal.copyImageToClipBoard(src)',
             '"linux"===process.platform?(info=external_electron_namespaceObject.nativeImage.createFromPath(src),'
             'info.isEmpty()?(()=>{throw new Error("Cannot decode clipboard image")})():'
             'external_electron_namespaceObject.clipboard.write({html:_html,image:info})):'
             '(external_electron_namespaceObject.clipboard.write({html:_html}),Pedestal.copyImageToClipBoard(src))')
    p.save()
    count = 0
    for filename in sorted(app.rglob("*.js")):
        if "node_modules" in filename.parts:
            continue
        source = filename.read_text(encoding="utf-8")
        def replace(match):
            value = match[0].replace('"win32"===process.platform', '"darwin"!==process.platform', 1)
            return value.replace(f';{match[6]}&&(', f';{match[6]}&&{match[5]}&&(', 1)
        source, found = THEME.subn(replace, source)
        if found:
            require(found == 1, f"Ambiguous ordinary suit-ui helper: {filename}")
            filename.write_text(source, encoding="utf-8")
            count += found
    require(count == 38, f"Unexpected ordinary suit-ui helpers: {count}")


def install(app, require):
    """Run after prepared platform overrides and the core/conference installers."""
    install_im(app, require)
    install_contact(app, require)
    install_search(app, require)
    install_repairs(app, require)
