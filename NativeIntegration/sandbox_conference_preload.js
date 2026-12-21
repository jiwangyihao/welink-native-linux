if (data.plugin === 'conference/dist/hwmService.html') {
  const { EventEmitter } = require('events');
  const __dirname = data.root + '/native';
  const path = {
    join: (...parts) => parts.join('/').replace(/\/{2,}/g, '/'),
    dirname: value => value.slice(0, value.lastIndexOf('/')),
    basename: value => value.slice(value.lastIndexOf('/') + 1),
    isAbsolute: value => value.startsWith('/')
  };
  function conferenceNative(action, value) {
    const reply = ipcRenderer.sendSync('welink:conference-native', action, value);
    if (!reply || reply.error) throw new Error(reply?.error || 'Conference request denied');
    return reply.result;
  }
  // Packaged service and bridge run together in the isolated world. Neither
  // broker envelopes nor adapter acknowledgements can be supplied by the page.
  /* conference modules */
  const methods = [
    'initAuth', 'initConf', 'prepareInvitationResolver', 'setProxy', 'exitConf',
    'usgLogin', 'usgLogout', 'getUsgToken', 'setSelfInfo', 'handleNativeTokenNotification',
    'openNetDetect', 'openMediaSet', 'getPendingCall', 'cancelPendingCall', 'startCall', 'startCtdCall',
    'enterAnonymousConfWithConfId', 'joinConfByID', 'oneKeyEnterConf', 'newJoinConfByLink',
    'createConf', 'getVMRList', 'changeVmrInfo', 'getConfInfo', 'addConfAttendee', 'getConfPstnNumber',
    'setMicState', 'setNoiseReduce',
    'setCameraState', 'setDisconnectAudio', 'setWaterMark', 'setCAVerification', 'changeNativeLangCode',
    'setShowMeetingWindow', 'getRenderWindowInfo', 'setUserSavePath', 'setShareScreenPermission',
    'setPicPath', 'getConfWindowInfo', 'getConfWindowPic', 'setCorpDepartMentInfo', 'setLogPath',
    'agreeVoiceprintStatement', 'showVoiceprintRecordWindow', 'configVoiceprintRecordWindow',
    'setEnableCapability', 'getErrorMessage', 'showToast', 'setRecordTipState', 'requireSession', 'rejected'
  ];
  const builders = ['sendConfigUISdk', 'sendCancelConfigUISdk', 'sendCancelFeedbackConfigUISdk',
    'sendUpdateOneRoomConfigUISdk', 'sendOpenDetailConfigUISdk', 'sendExtMeetingConfigUISdk',
    'sendGuestInviteBtnShowConfigUISdk', 'callOtherNumBtnConfigUISdk'];
  let connected = false;
  contextBridge.exposeInMainWorld('desktopConference', {
    connect(page, handlers) {
      if (connected) throw new Error('Conference already connected');
      const notifications = new EventEmitter();
      let serial = 0;
      const request = (cmd, param) => conferenceNative('request', { cmd, param, sno: ++serial });
      const sdk = {
        init: params => request(50, params), usgLogin: params => request(1032, params),
        getMeetingToken: () => request(1001), usgLogout: () => request(1030),
        setMultiNotifyFunc: (id, fn) => notifications.on(String(id), fn),
        removeNotify: (id, fn) => notifications.removeListener(String(id), fn),
        getCustomMinutesData: page.minutes
      };
      for (const name of builders) sdk[name] = (...args) => page.build(name, args);
      window.notifyJsTupCallback = page.notify;
      const store = { getStore: page.read, setStore: page.write };
      const service = meeting.createService({ window, Pedestal: page.pedestal, sdk, getStore: () => store });
      service.bindAppHandlers(handlers);
      service.dispatch = page.dispatch;
      ipcRenderer.on('welink:conference-notify', (_event, message) => {
        notifications.emit(String(message.notify), message);
        page.notify(message);
      });
      const api = { session() {
        const { intent, generation, account } = service.bridge;
        return { intent, generation, account: !!account };
      } };
      for (const name of [...methods, ...builders]) api[name] = (...args) => service[name](...args);
      conferenceNative('start');
      console.info('Desktop conference callback registered');
      connected = true;
      return api;
    }
  });
}
