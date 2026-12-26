'use strict';
// The sharing tab is normally in the background. A worker can encode a
// transferred VideoFrame without waiting for an idle slot on that page.
let canvas, ctx;
self.onmessage = async ({data:{frame, width, height}}) => {
  try {
    try {
      if (!canvas || canvas.width !== width || canvas.height !== height) {
        canvas = new OffscreenCanvas(width, height);
        ctx = canvas.getContext('2d', {alpha:false});
      }
      ctx.drawImage(frame, 0, 0, width, height);
    } finally {
      frame.close();
    }
    const blob = await canvas.convertToBlob({type:'image/jpeg', quality:.94});
    self.postMessage(blob);
  } catch {
    // Let the page fall back to canvas capture on the next fresh frame.
    self.postMessage(null);
  }
};
