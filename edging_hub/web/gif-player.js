// Native animated images cannot freeze on the current frame. Decode one frame
// ahead instead of expanding a whole GIF into uncompressed frames.
export class GifPlayer {
  constructor(canvas) {
    this.canvas=canvas;
    this.context=canvas.getContext('2d');
    this.index=0;
    this.timer=null;
    this.due=0;
    this.remaining=0;
    this.running=false;
    this.reading=false;
    this.closed=false;
  }

  async open(blob) {
    const data=await blob.arrayBuffer();
    if (this.closed) return;
    this.decoder=new ImageDecoder({data,type:'image/gif'});
    await this.decoder.tracks.ready;
    if (this.closed) return;
    const {image}=await this.decoder.decode({frameIndex:0});
    this.draw(image);
    this.index=1;
  }

  draw(image) {
    try {
      if (this.closed) return;
      const {canvas,context}=this;
      if (canvas.width!==image.displayWidth || canvas.height!==image.displayHeight) {
        canvas.width=image.displayWidth;
        canvas.height=image.displayHeight;
      }
      context.clearRect(0,0,canvas.width,canvas.height);
      context.drawImage(image,0,0);
      this.remaining=Math.max(20,(image.duration ?? 100000)/1000);
    } finally {
      image.close();
    }
  }

  play() {
    if (this.closed || this.running || !this.decoder) return;
    this.running=true;
    this.schedule();
  }

  pause() {
    this.running=false;
    if (this.timer!==null) {
      this.remaining=Math.max(0,this.due-performance.now());
      clearTimeout(this.timer);
      this.timer=null;
    }
  }

  schedule() {
    const count=this.decoder.tracks.selectedTrack.frameCount;
    if (!this.running || this.reading || this.timer!==null || count<2) return;
    this.due=performance.now()+this.remaining;
    this.timer=setTimeout(async()=>{
      this.timer=null;
      this.remaining=0;
      this.reading=true;
      try {
        const {image}=await this.decoder.decode({frameIndex:this.index%count});
        if (this.running && !this.closed) {
          this.draw(image);
          this.index++;
        } else image.close();
      } catch {
        this.running=false;
      } finally {
        this.reading=false;
        if (this.running && !this.closed) this.schedule();
      }
    },this.remaining);
  }

  close() {
    this.pause();
    this.closed=true;
    this.decoder?.close();
  }
}
