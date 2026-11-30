<template>
  <view class="container">
    <!-- 顶部状态栏 -->
    <view class="header">
      <text class="brand">ANICROP STUDIO // GEO-TRACKER</text>
      <text class="title">⚡ 极客外景轨迹打卡机</text>
    </view>

    <!-- 核心仪表盘 -->
    <view class="dashboard">
      <view class="status-indicator">
        <view :class="['dot', isRecording ? 'dot-active' : '']"></view>
        <text class="status-text">
          {{ isRecording ? `记录中 · ${posSourceLabel}` : '就绪待命' }}
        </text>
      </view>

      <view class="grid-stats">
        <view class="stat-box">
          <text class="stat-num">{{ trackPoints.length }}</text>
          <text class="stat-lbl">已记录轨迹点</text>
        </view>
        <view class="stat-box">
          <text class="stat-num">{{ formattedDuration }}</text>
          <text class="stat-lbl">作业时长</text>
        </view>
      </view>

      <view class="gps-readout">
        <view class="row">
          <text class="tag">纬度 (LAT):</text>
          <text class="val">{{ currentPos.lat !== null ? currentPos.lat.toFixed(6) : '--' }}</text>
        </view>
        <view class="row">
          <text class="tag">经度 (LON):</text>
          <text class="val">{{ currentPos.lon !== null ? currentPos.lon.toFixed(6) : '--' }}</text>
        </view>
        <view class="row">
          <text class="tag">海拔 (ALT):</text>
          <text class="val">{{ hasValidAlt ? currentPos.alt.toFixed(1) + ' m' : '0.0 m (未锁3D星)' }}</text>
        </view>
        <view class="row">
          <text class="tag">定位精度 (ACC):</text>
          <text class="val" :style="{ color: currentPos.acc <= 25 ? '#4ade80' : (currentPos.acc <= 150 ? '#38bdf8' : '#facc15') }">
            {{ currentPos.acc ? '± ' + currentPos.acc.toFixed(1) + ' m' : '--' }}
          </text>
        </view>
        <view class="row">
          <text class="tag">更新时间:</text>
          <text class="val">{{ currentPos.timeStr || '--:--:--' }}</text>
        </view>
      </view>
    </view>

    <!-- 后台保活与常驻通知组件 -->
    <BgKeepAlive
      ref="bgKeepAlive"
      :recording="isRecording"
      :points="trackPoints.length"
      :duration="formattedDuration"
    />

    <!-- 断流震动提醒开关（可随时屏蔽） -->
    <view class="alert-bar" @click="toggleMuteAlert">
      <text class="alert-lbl">
        {{ muteLostAlert ? '🔕 断流震动提醒：已屏蔽 (静音)' : '🔔 断流震动提醒：开启 (失联2分钟震动)' }}
      </text>
      <text class="alert-btn">{{ muteLostAlert ? '点击开启' : '点击屏蔽' }}</text>
    </view>

    <!-- 主操作区 -->
    <view class="action-dock">
      <button 
        :class="['btn-main', isRecording ? 'btn-stop' : 'btn-start']" 
        @click="toggleRecording"
      >
        {{ isRecording ? '🛑 结束打卡' : '🚀 启动混合轨迹记录' }}
      </button>

      <view class="sub-actions">
        <button class="btn-sub" @click="exportGPX">📁 导出标准 GPX</button>
        <button class="btn-sub" @click="openBuiltInBrowser">🌐 内置浏览器传 PC</button>
      </view>
      <button class="btn-clear" @click="clearTrack">🗑️ 清空当前轨迹</button>
    </view>

    <!-- 底部提示 -->
    <view class="tip-card">
      <text class="tip-title">💡 混合定位策略（室外+室内全覆盖）</text>
      <text class="tip-desc">• 室外自动走硬件卫星（3~15m 精度）；进场馆遮挡超 18 秒自动切移动数据/基站/Wi-Fi 辅助定位（不断档）；</text>
      <text class="tip-desc">• 全程输出标准 WGS-84 坐标，直接对撞相机 EXIF 与高德地图。</text>
    </view>

    <!-- 最底部：防误触高级功能入口（灰色带下划线文字） -->
    <view class="advanced-footer">
      <text class="adv-link" @click="openAdvancedPage">高级功能</text>
    </view>
  </view>
</template>

<script>
import BgKeepAlive from '@/components/BgKeepAlive.vue';

export default {
  components: {
    BgKeepAlive
  },
  data() {
    return {
      isRecording: false,
      watchId: null,
      timerId: null,
      hybridTimerId: null,
      startTime: 0,
      elapsedSec: 0,
      lastGpsFixTime: 0,
      lastAnyFixTime: 0,
      lastAlertTime: 0,
      posSource: 'none', // 'gps' | 'net' | 'none'
      muteLostAlert: false,
      currentPos: {
        lat: null,
        lon: null,
        alt: 0,
        acc: 0,
        timeStr: ''
      },
      trackPoints: []
    };
  },
  computed: {
    formattedDuration() {
      const h = Math.floor(this.elapsedSec / 3600);
      const m = Math.floor((this.elapsedSec % 3600) / 60);
      const s = this.elapsedSec % 60;
      return `${h.toString().padStart(2, '0')}:${m.toString().padStart(2, '0')}:${s.toString().padStart(2, '0')}`;
    },
    hasValidAlt() {
      return this.currentPos.alt !== null && this.currentPos.alt !== undefined && Math.abs(this.currentPos.alt) > 0.01;
    },
    posSourceLabel() {
      if (this.posSource === 'gps') return '🛰️ 卫星高精度';
      if (this.posSource === 'net') return '📶 移动网络/Wi-Fi辅助';
      return '🔍 正在搜星/基站定位...';
    }
  },
  onLoad() {
    this.muteLostAlert = !!uni.getStorageSync('anicrop_mute_lost_alert');
  },
  onShow() {
    if (!this.isRecording) {
      const cached = uni.getStorageSync('anicrop_saved_track');
      this.trackPoints = Array.isArray(cached) ? cached : [];
    }
  },
  onHide() {
    if (this.isRecording && this.$refs.bgKeepAlive) {
      this.$refs.bgKeepAlive.updateNotification();
    }
  },
  methods: {
    toggleMuteAlert() {
      this.muteLostAlert = !this.muteLostAlert;
      uni.setStorageSync('anicrop_mute_lost_alert', this.muteLostAlert);
      uni.showToast({
        title: this.muteLostAlert ? '已屏蔽断流震动提醒' : '已开启断流震动提醒',
        icon: 'none'
      });
    },
    openAdvancedPage() {
      if (this.isRecording) {
        uni.showToast({ title: '请先结束当前记录', icon: 'none' });
        return;
      }
      uni.navigateTo({
        url: '/pages/advanced/advanced'
      });
    },
    toggleRecording() {
      if (this.isRecording) {
        this.stopRecording();
      } else {
        this.startHybridRecording();
      }
    },
    startHybridRecording() {
      const now = Date.now();
      this.isRecording = true;
      this.startTime = now;
      this.elapsedSec = 0;
      this.lastGpsFixTime = 0;
      this.lastAnyFixTime = now;
      this.lastAlertTime = 0;
      this.posSource = 'none';

      // #ifdef APP-PLUS
      // 1. 卫星主通道：高精度持续监听
      this.watchId = plus.geolocation.watchPosition(
        (pos) => {
          this.handlePosition(pos, 'gps');
        },
        () => {},
        {
          provider: 'system',
          enableHighAccuracy: true,
          geocode: false,
          maximumAge: 1000,
          timeout: 8000
        }
      );

      // 2. 启动瞬间先拿一次移动网络/Wi-Fi 坐标秒出点（不等冷启动搜星）
      this._pollNetworkPosition();

      // 3. 每 15 秒混合巡检 + 断流看门狗
      this.hybridTimerId = setInterval(() => {
        const cur = Date.now();
        // 超过 18 秒没拿到高质量卫星点，自动走移动数据/基站/Wi-Fi 补点
        if (cur - this.lastGpsFixTime >= 18000) {
          this._pollNetworkPosition();
        }
        // 看门狗：超过 120 秒没有任何新定位回调，触发震动提醒（可屏蔽）
        if (!this.muteLostAlert && (cur - this.lastAnyFixTime >= 120000) && (cur - this.lastAlertTime >= 120000)) {
          this.lastAlertTime = cur;
          try {
            plus.device.vibrate(450);
          } catch (e) {}
          uni.showToast({
            title: '⚠️ 已超过 2 分钟未获取新定位',
            icon: 'none',
            duration: 3500
          });
        }
      }, 15000);
      // #endif

      this.timerId = setInterval(() => {
        this.elapsedSec++;
      }, 1000);
      uni.showToast({ title: '已开启混合定位记录', icon: 'success' });
    },
    _pollNetworkPosition() {
      // #ifdef APP-PLUS
      plus.geolocation.getCurrentPosition(
        (pos) => {
          // 如果 15 秒内刚收到过更准的卫星点，就不让网络点覆盖
          if (Date.now() - this.lastGpsFixTime < 15000) return;
          this.handlePosition(pos, 'net');
        },
        () => {},
        {
          provider: 'system',
          enableHighAccuracy: false,
          geocode: false,
          maximumAge: 5000,
          timeout: 8000
        }
      );
      // #endif
    },
    stopRecording() {
      // #ifdef APP-PLUS
      if (this.watchId !== null) {
        plus.geolocation.clearWatch(this.watchId);
        this.watchId = null;
      }
      // #endif

      if (this.timerId) {
        clearInterval(this.timerId);
        this.timerId = null;
      }
      if (this.hybridTimerId) {
        clearInterval(this.hybridTimerId);
        this.hybridTimerId = null;
      }
      this.isRecording = false;
      this.posSource = 'none';

      uni.setStorageSync('anicrop_saved_track', this.trackPoints);
      uni.showModal({
        title: '记录完成',
        content: `共捕获 ${this.trackPoints.length} 个轨迹点，是否立即导出？`,
        confirmText: '去导出',
        success: (res) => {
          if (res.confirm) {
            this.exportGPX();
          }
        }
      });
    },
    handlePosition(pos, source = 'gps') {
      const coords = pos.coords;
      const now = Date.now();
      const acc = coords.accuracy || 0;

      // 精度门槛区分对待：卫星卡 80m，室内移动网络/Wi-Fi 放宽到 350m
      if (source === 'gps' && acc > 80) return;
      if (source === 'net' && acc > 350) return;

      if (source === 'gps' && acc <= 40) {
        this.lastGpsFixTime = now;
      }
      this.lastAnyFixTime = now;
      this.posSource = source;

      const d = new Date(now);
      const timeStr = `${d.getHours().toString().padStart(2, '0')}:${d.getMinutes().toString().padStart(2, '0')}:${d.getSeconds().toString().padStart(2, '0')}`;
      const safeAlt = (coords.altitude !== null && coords.altitude !== undefined) ? coords.altitude : 0.0;

      this.currentPos = {
        lat: coords.latitude,
        lon: coords.longitude,
        alt: safeAlt,
        acc: acc,
        timeStr: timeStr
      };

      if (this.trackPoints.length > 0) {
        const last = this.trackPoints[this.trackPoints.length - 1];
        const dist = this.calcDistance(last.lat, last.lon, coords.latitude, coords.longitude);
        const dt = (now - last.t) / 1000;
        if (dist < 3.0 && dt < 10) {
          return;
        }
      }

      this.trackPoints.push({
        t: now,
        lat: coords.latitude,
        lon: coords.longitude,
        alt: safeAlt,
        acc: acc
      });

      if (this.trackPoints.length % 15 === 0) {
        uni.setStorageSync('anicrop_saved_track', this.trackPoints);
      }
    },
    calcDistance(lat1, lon1, lat2, lon2) {
      const R = 6371000;
      const dLat = (lat2 - lat1) * Math.PI / 180;
      const dLon = (lon2 - lon1) * Math.PI / 180;
      const a = Math.sin(dLat / 2) * Math.sin(dLat / 2) +
                Math.cos(lat1 * Math.PI / 180) * Math.cos(lat2 * Math.PI / 180) *
                Math.sin(dLon / 2) * Math.sin(dLon / 2);
      const c = 2 * Math.atan2(Math.sqrt(a), Math.sqrt(1 - a));
      return R * c;
    },
    generateGPXContent() {
      let gpx = `<?xml version="1.0" encoding="UTF-8"?>\n`;
      gpx += `<gpx version="1.1" creator="AnicropTracker-H5" xmlns="http://www.topografix.com/GPX/1/1">\n`;
      gpx += `  <trk>\n    <name>Anicrop_Track_${new Date().toISOString().slice(0, 10)}</name>\n    <trkseg>\n`;

      for (const pt of this.trackPoints) {
        const isoTime = new Date(pt.t).toISOString();
        gpx += `      <trkpt lat="${pt.lat.toFixed(6)}" lon="${pt.lon.toFixed(6)}">\n`;
        gpx += `        <ele>${(pt.alt || 0).toFixed(1)}</ele>\n`;
        gpx += `        <time>${isoTime}</time>\n`;
        gpx += `      </trkpt>\n`;
      }
      gpx += `    </trkseg>\n  </trk>\n</gpx>`;
      return gpx;
    },
    exportGPX() {
      if (this.trackPoints.length === 0) {
        uni.showToast({ title: '暂无轨迹数据', icon: 'none' });
        return;
      }
      const gpxStr = this.generateGPXContent();
      const fn = `track_${Date.now()}.gpx`;

      // #ifdef APP-PLUS
      if (plus.os.name === 'Android') {
        try {
          const main = plus.android.runtimeMainActivity();
          const Intent = plus.android.importClass('android.content.Intent');
          plus.android.importClass('android.content.ContentResolver');
          plus.android.importClass('java.io.OutputStream');
          const OutputStreamWriter = plus.android.importClass('java.io.OutputStreamWriter');
          const BufferedWriter = plus.android.importClass('java.io.BufferedWriter');
          const REQ_SAVE_GPX = 9528;

          const intent = new Intent(Intent.ACTION_CREATE_DOCUMENT);
          intent.addCategory(Intent.CATEGORY_OPENABLE);
          intent.setType('*/*');
          intent.putExtra(Intent.EXTRA_TITLE, fn);

          main.onActivityResult = (requestCode, resultCode, data) => {
            if (requestCode === REQ_SAVE_GPX) {
              if (resultCode === -1 && data) {
                try {
                  const uri = plus.android.invoke(data, 'getData');
                  const resolver = plus.android.invoke(main, 'getContentResolver');
                  const outStream = plus.android.invoke(resolver, 'openOutputStream', uri);
                  const osw = new OutputStreamWriter(outStream, 'UTF-8');
                  const bw = new BufferedWriter(osw);
                  plus.android.invoke(bw, 'write', gpxStr);
                  plus.android.invoke(bw, 'flush');
                  plus.android.invoke(bw, 'close');
                  plus.android.invoke(osw, 'close');
                  plus.android.invoke(outStream, 'close');
                  uni.showToast({ title: `🎉 已保存 (${gpxStr.length} 字符)`, icon: 'success' });
                } catch (writeErr) {
                  uni.showModal({
                    title: '写入失败，已切回默认目录',
                    content: String(writeErr),
                    showCancel: false
                  });
                  this._fallbackWrite(fn, gpxStr);
                }
              } else {
                uni.showToast({ title: '已取消保存', icon: 'none' });
              }
            }
          };

          main.startActivityForResult(intent, REQ_SAVE_GPX);
          return;
        } catch (e) {
          this._fallbackWrite(fn, gpxStr);
          return;
        }
      }
      this._fallbackWrite(fn, gpxStr);
      // #endif

      // #ifdef H5
      const blob = new Blob([gpxStr], { type: 'application/gpx+xml' });
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = fn;
      a.click();
      URL.revokeObjectURL(url);
      // #endif
    },
    _fallbackWrite(fn, gpxStr) {
      const realDownloadUrl = 'file:///storage/emulated/0/Download/';
      plus.io.resolveLocalFileSystemURL(realDownloadUrl, (dirEntry) => {
        dirEntry.getFile(fn, { create: true }, (fileEntry) => {
          fileEntry.createWriter((writer) => {
            writer.onwrite = () => {
              uni.showModal({
                title: 'GPX 已保存 (默认下载目录)',
                content: fileEntry.fullPath,
                showCancel: false
              });
            };
            writer.write(gpxStr);
          });
        });
      }, () => {
        plus.io.requestFileSystem(plus.io.PUBLIC_DOWNLOADS, (fs) => {
          fs.root.getFile(fn, { create: true }, (fileEntry) => {
            fileEntry.createWriter((writer) => {
              writer.onwrite = () => {
                uni.showModal({
                  title: '已存入应用下载目录',
                  content: fileEntry.fullPath,
                  showCancel: false
                });
              };
              writer.write(gpxStr);
            });
          });
        });
      });
    },
    openBuiltInBrowser() {
      const savedUrl = uni.getStorageSync('anicrop_last_pc_url') || '192.168.1.5:9527';
      uni.showModal({
        title: '打开内置浏览器 (输入电脑 IP)',
        editable: true,
        content: savedUrl,
        placeholderText: '例如: 192.168.1.5:9527',
        confirmText: '打开网页',
        success: (res) => {
          if (!res.confirm || !res.content) return;
          let targetUrl = res.content.trim();
          if (!targetUrl) return;
          uni.setStorageSync('anicrop_last_pc_url', targetUrl);
          if (!/^https?:\/\//i.test(targetUrl)) {
            targetUrl = 'http://' + targetUrl;
          }

          // #ifdef APP-PLUS
          const oldWv = plus.webview.getWebviewById('anicrop_airlink_browser');
          if (oldWv) {
            oldWv.close('none');
          }

          plus.nativeUI.showWaiting('正在连接电脑 AirLink...');
          const wv = plus.webview.create(targetUrl, 'anicrop_airlink_browser', {
            top: '0px',
            bottom: '0px',
            background: '#09090b',
            titleNView: {
              titleText: 'AirLink 局域网传输',
              backgroundColor: '#141418',
              titleColor: '#38bdf8',
              autoBackButton: true
            }
          });

          wv.addEventListener('loaded', () => {
            plus.nativeUI.closeWaiting();
          });

          wv.addEventListener('error', (e) => {
            plus.nativeUI.closeWaiting();
            uni.showModal({
              title: '网页加载失败',
              content: `无法打开 ${targetUrl}\n错误: ${e.message || '连接超时/被拒绝'}\n\n请检查：\n1. 电脑端 AirLink 是否显示“服务运行中”\n2. Windows 防火墙是否放行了 9527 端口`,
              confirmText: '用系统浏览器试下',
              cancelText: '关闭',
              success: (mRes) => {
                wv.close('none');
                if (mRes.confirm) {
                  plus.runtime.openURL(targetUrl);
                }
              }
            });
          });

          wv.show('slide-in-right', 220);
          // #endif

          // #ifdef H5
          window.open(targetUrl, '_blank');
          // #endif
        }
      });
    },
    clearTrack() {
      uni.showModal({
        title: '确认清空',
        content: '确定要抹掉当前记录的轨迹吗？',
        success: (res) => {
          if (res.confirm) {
            this.trackPoints = [];
            this.elapsedSec = 0;
            uni.removeStorageSync('anicrop_saved_track');
            uni.showToast({ title: '已清空', icon: 'none' });
          }
        }
      });
    }
  }
};
</script>

<style scoped>
.container {
  min-height: 100vh;
  background-color: #09090b;
  color: #f4f4f5;
  padding: 40rpx 32rpx;
  box-sizing: border-box;
  display: flex;
  flex-direction: column;
}

.header {
  margin-top: 40rpx;
  margin-bottom: 30rpx;
}
.brand {
  font-size: 22rpx;
  color: #38bdf8;
  font-weight: 800;
  letter-spacing: 2rpx;
}
.title {
  font-size: 40rpx;
  font-weight: 700;
  margin-top: 8rpx;
  display: block;
}

.dashboard {
  background-color: #141418;
  border: 1px solid #27272f;
  border-radius: 20rpx;
  padding: 30rpx;
  margin-bottom: 20rpx;
}

.status-indicator {
  display: flex;
  align-items: center;
  margin-bottom: 24rpx;
}
.dot {
  width: 18rpx;
  height: 18rpx;
  border-radius: 50%;
  background-color: #71717a;
  margin-right: 14rpx;
}
.dot-active {
  background-color: #22c55e;
  box-shadow: 0 0 16rpx #22c55e;
}
.status-text {
  font-size: 26rpx;
  font-weight: 600;
  color: #d4d4d8;
}

.grid-stats {
  display: flex;
  justify-content: space-between;
  margin-bottom: 30rpx;
  border-bottom: 1px solid #27272a;
  padding-bottom: 24rpx;
}
.stat-box {
  flex: 1;
}
.stat-num {
  font-size: 52rpx;
  font-weight: 800;
  color: #38bdf8;
  font-family: monospace;
  display: block;
}
.stat-lbl {
  font-size: 22rpx;
  color: #a1a1aa;
}

.gps-readout {
  display: flex;
  flex-direction: column;
  gap: 12rpx;
}
.row {
  display: flex;
  justify-content: space-between;
  font-size: 26rpx;
}
.tag {
  color: #71717a;
}
.val {
  font-family: monospace;
  font-weight: 600;
  color: #f4f4f5;
}

.alert-bar {
  background-color: #141418;
  border: 1px solid #27272f;
  border-radius: 12rpx;
  padding: 14rpx 22rpx;
  margin-bottom: 24rpx;
  display: flex;
  align-items: center;
  justify-content: space-between;
}
.alert-lbl {
  font-size: 23rpx;
  color: #d4d4d8;
}
.alert-btn {
  font-size: 22rpx;
  color: #38bdf8;
  font-weight: bold;
}

.action-dock {
  display: flex;
  flex-direction: column;
  gap: 18rpx;
}
.btn-main {
  width: 100%;
  padding: 22rpx;
  border-radius: 14rpx;
  font-size: 32rpx;
  font-weight: bold;
  border: none;
}
.btn-start {
  background-color: #0284c7;
  color: #ffffff;
}
.btn-stop {
  background-color: #dc2626;
  color: #ffffff;
}

.sub-actions {
  display: flex;
  gap: 16rpx;
}
.btn-sub {
  flex: 1;
  background-color: #27272a;
  color: #e4e4e7;
  font-size: 28rpx;
  border: 1px solid #3f3f46;
  border-radius: 12rpx;
  padding: 14rpx 0;
}

.btn-clear {
  background-color: transparent;
  color: #ef4444;
  font-size: 24rpx;
  border: none;
  margin-top: 6rpx;
}

.tip-card {
  margin-top: 24rpx;
  background-color: #18181c;
  border-left: 6rpx solid #38bdf8;
  padding: 20rpx;
  border-radius: 8rpx;
}
.tip-title {
  font-size: 24rpx;
  font-weight: bold;
  color: #38bdf8;
  margin-bottom: 8rpx;
  display: block;
}
.tip-desc {
  font-size: 20rpx;
  color: #a1a1aa;
  line-height: 1.5;
  display: block;
}

.advanced-footer {
  margin-top: auto;
  padding-top: 36rpx;
  padding-bottom: 24rpx;
  display: flex;
  justify-content: center;
}
.adv-link {
  font-size: 24rpx;
  color: #71717a;
  text-decoration: underline;
  padding: 10rpx 24rpx;
}
</style>