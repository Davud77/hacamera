/**
 * Adaptive Cam Bridge Lovelace Card
 * Starts playback instantly via WebRTC (go2rtc) or pre-buffered fast HLS,
 * then automatically upgrades to the high-resolution stream without flicker.
 *
 * Resource URL: /adaptive_cam_bridge/adaptive-cam-card.js
 */
class AdaptiveCamCard extends HTMLElement {
  setConfig(config) {
    if (!config.entity) {
      throw new Error("Please define a camera entity");
    }
    this._config = {
      upgrade_delay_ms: 2000,
      show_telemetry: true,
      ...config,
    };
    if (!this._initialized) {
      this._initialized = true;
      this._renderShell();
    }
  }

  set hass(hass) {
    this._hass = hass;
    const stateObj = hass.states[this._config.entity];
    if (!stateObj) return;

    const statusUrl = stateObj.attributes?.adaptive_card_status_url;
    const tier = stateObj.attributes?.active_tier || "fastest";
    const latency = stateObj.attributes?.startup_latency_ms ?? "-";

    if (this._badgeEl) {
      this._badgeEl.textContent = `${tier.toUpperCase()} • ${latency}ms`;
    }
    if (statusUrl && !this._started) {
      this._started = true;
      this._startAdaptivePlayback(statusUrl);
    }
  }

  _renderShell() {
    this.innerHTML = `
      <ha-card style="overflow:hidden; position:relative; background:#000;">
        <div style="position:relative; width:100%; aspect-ratio:16/9;">
          <video id="acb-video-fast" autoplay muted playsinline style="width:100%; height:100%; object-fit:cover; display:block;"></video>
          <video id="acb-video-high" autoplay muted playsinline style="width:100%; height:100%; object-fit:cover; position:absolute; inset:0; opacity:0; transition:opacity 0.25s ease;"></video>
          <div id="acb-badge" style="position:absolute; top:10px; right:10px; background:rgba(0,0,0,0.65); color:#fff; padding:4px 8px; border-radius:6px; font-size:11px; font-family:monospace;">
            FAST-START
          </div>
        </div>
      </ha-card>
    `;
    this._fastVideo = this.querySelector("#acb-video-fast");
    this._highVideo = this.querySelector("#acb-video-high");
    this._badgeEl = this.querySelector("#acb-badge");
    if (!this._config.show_telemetry && this._badgeEl) {
      this._badgeEl.style.display = "none";
    }
  }

  async _startAdaptivePlayback(statusUrl) {
    try {
      const resp = await this._hass.fetchWithAuth(statusUrl);
      if (!resp.ok) return;
      const data = await resp.json();

      const fastStarted = await this._playTier(this._fastVideo, data, "fast", data.fast_hls_url);
      if (fastStarted && data.auto_quality && data.high_hls_url) {
        setTimeout(async () => {
          const ok = await this._playTier(this._highVideo, data, "high", data.high_hls_url);
          if (ok) {
            this._highVideo.onplaying = () => {
              this._highVideo.style.opacity = "1";
              if (this._badgeEl) {
                this._badgeEl.textContent = `HIGH • ${data.startup_latency_ms}ms`;
              }
            };
          }
        }, this._config.upgrade_delay_ms);
      }
    } catch (err) {
      console.warn("AdaptiveCamCard error:", err);
    }
  }

  async _playTier(videoEl, data, tier, hlsUrl) {
    if (data.go2rtc_active && data.webrtc_url) {
      try {
        const pc = new RTCPeerConnection({ iceServers: [{ urls: "stun:stun.l.google.com:19302" }] });
        pc.addTransceiver("video", { direction: "recvonly" });
        pc.addTransceiver("audio", { direction: "recvonly" });
        pc.ontrack = (ev) => {
          if (videoEl.srcObject !== ev.streams[0]) {
            videoEl.srcObject = ev.streams[0];
          }
        };
        const offer = await pc.createOffer();
        await pc.setLocalDescription(offer);
        const res = await this._hass.fetchWithAuth(data.webrtc_url, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ sdp: offer.sdp, tier }),
        });
        if (res.ok) {
          const ans = await res.json();
          await pc.setRemoteDescription(new RTCSessionDescription({ type: "answer", sdp: ans.sdp }));
          return true;
        }
        pc.close();
      } catch (_e) {
        // Fallback to HLS
      }
    }

    if (hlsUrl && videoEl.canPlayType("application/vnd.apple.mpegurl")) {
      videoEl.src = hlsUrl;
      return true;
    }
    return false;
  }

  getCardSize() {
    return 4;
  }
}

customElements.define("adaptive-cam-card", AdaptiveCamCard);
window.customCards = window.customCards || [];
window.customCards.push({
  type: "adaptive-cam-card",
  name: "Adaptive Cam Bridge Card",
  description: "Instant fast-start camera card with automatic quality upgrade.",
});
