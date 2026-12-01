(() => {
  window.qaCapture = {};
  const createSource = AudioContext.prototype.createMediaStreamSource;
  AudioContext.prototype.createMediaStreamSource = function(stream) {
    const source = createSource.call(this, stream);
    qaCapture.context = this;
    qaCapture.stream = stream;
    return source;
  };

  const Worklet = window.AudioWorkletNode;
  window.AudioWorkletNode = class extends Worklet {
    constructor(...args) {
      super(...args);
      qaCapture.worklet = this;
    }
  };
})();
