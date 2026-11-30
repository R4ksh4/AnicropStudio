<template>
  <view class="keepalive-bar" @click="requestIgnoreBattery">
    <view class="ka-left">
      <view :class="['ka-dot', batteryIgnored ? 'ka-ok' : 'ka-warn']"></view>
      <text class="ka-text">
        {{ batteryIgnored ? '🔋 后台省电已关闭 (防杀后台就绪)' : '⚠️ 后台省电未关 (点此放行白名单)' }}
      </text>
    </view>
    <text v-if="!batteryIgnored" class="ka-action">去关闭 ›</text>
  </view>
</template>

<script>
const NOTIF_ID = 9527;
const CHANNEL_ID = 'anicrop_tracker_ch_v2';

export default {
  name: 'BgKeepAlive',
  props: {
    recording: { type: Boolean, default: false },
    points: { type: Number, default: 0 },
    duration: { type: String, default: '00:00:00' }
  },
  data() {
    return {
      batteryIgnored: false,
      wakeLock: null,
      notifErrorShown: false
    };
  },
  mounted() {
    this.checkBatteryStatus();
    this.ensureNotifyPermission();
  },
  beforeUnmount() {
    this.stopKeepAlive();
  },
  watch: {
    recording(val) {
      if (val) {
        this.startKeepAlive();
      } else {
        this.stopKeepAlive();
      }
    },
    points() {
      if (this.recording) {
        this.updateNotification();
      }
    },
    duration() {
      if (this.recording) {
        this.updateNotification();
      }
    }
  },
  methods: {
    ensureNotifyPermission() {
      // #ifdef APP-PLUS
      if (plus.os.name !== 'Android') return;
      try {
        plus.android.requestPermissions(
          ['android.permission.POST_NOTIFICATIONS'],
          () => {},
          () => {}
        );
      } catch (e) {}
      // #endif
    },

    checkBatteryStatus() {
      // #ifdef APP-PLUS
      if (plus.os.name !== 'Android') {
        this.batteryIgnored = true;
        return;
      }
      try {
        const main = plus.android.runtimeMainActivity();
        const pm = plus.android.invoke(main, 'getSystemService', 'power');
        const pkg = plus.android.invoke(main, 'getPackageName');
        this.batteryIgnored = !!plus.android.invoke(pm, 'isIgnoringBatteryOptimizations', pkg);
      } catch (e) {
        this.batteryIgnored = false;
      }
      // #endif
    },

    requestIgnoreBattery() {
      // #ifdef APP-PLUS
      if (plus.os.name !== 'Android') return;
      try {
        const main = plus.android.runtimeMainActivity();
        const pm = plus.android.invoke(main, 'getSystemService', 'power');
        const pkg = plus.android.invoke(main, 'getPackageName');
        const ignored = !!plus.android.invoke(pm, 'isIgnoringBatteryOptimizations', pkg);
        this.batteryIgnored = ignored;
        if (ignored) {
          uni.showToast({ title: '已处于电池白名单，无需重复设置', icon: 'none' });
          return;
        }
        const Intent = plus.android.importClass('android.content.Intent');
        const Uri = plus.android.importClass('android.net.Uri');
        const uri = plus.android.invoke(Uri, 'parse', 'package:' + pkg);
        const intent = new Intent('android.settings.REQUEST_IGNORE_BATTERY_OPTIMIZATIONS', uri);
        plus.android.invoke(main, 'startActivity', intent);
        setTimeout(() => this.checkBatteryStatus(), 1500);
      } catch (e) {
        uni.showModal({
          title: '请手动关闭省电限制',
          content: '请在手机【设置 -> 应用管理 -> AnicropTracker -> 耗电管理】中开启“允许后台运行 / 无限制”。',
          showCancel: false
        });
      }
      // #endif
    },

    startKeepAlive() {
      this.notifErrorShown = false;
      this.checkBatteryStatus();
      if (!this.batteryIgnored) {
        this.requestIgnoreBattery();
      }
      // #ifdef APP-PLUS
      if (plus.os.name !== 'Android') return;
      try {
        const main = plus.android.runtimeMainActivity();
        const pm = plus.android.invoke(main, 'getSystemService', 'power');
        if (!this.wakeLock) {
          this.wakeLock = plus.android.invoke(pm, 'newWakeLock', 1, 'AnicropTracker:GpsLock');
        }
        if (this.wakeLock && !plus.android.invoke(this.wakeLock, 'isHeld')) {
          plus.android.invoke(this.wakeLock, 'acquire');
        }
      } catch (e) {}
      this.updateNotification();
      // #endif
    },

    stopKeepAlive() {
      // #ifdef APP-PLUS
      if (plus.os.name !== 'Android') return;
      try {
        if (this.wakeLock && plus.android.invoke(this.wakeLock, 'isHeld')) {
          plus.android.invoke(this.wakeLock, 'release');
        }
      } catch (e) {}
      try {
        const main = plus.android.runtimeMainActivity();
        const nm = plus.android.invoke(main, 'getSystemService', 'notification');
        plus.android.invoke(nm, 'cancel', NOTIF_ID);
      } catch (e) {}
      // #endif
    },

    updateNotification() {
      // #ifdef APP-PLUS
      if (plus.os.name !== 'Android') return;
      try {
        const main = plus.android.runtimeMainActivity();
        const nm = plus.android.invoke(main, 'getSystemService', 'notification');
        const BuildVersion = plus.android.importClass('android.os.Build$VERSION');
        const sdkInt = plus.android.getAttribute(BuildVersion, 'SDK_INT') || 26;
        const Builder = plus.android.importClass('android.app.Notification$Builder');
        const PendingIntent = plus.android.importClass('android.app.PendingIntent');

        let builder = null;
        if (sdkInt >= 26) {
          const NotificationChannel = plus.android.importClass('android.app.NotificationChannel');
          // 3 = IMPORTANCE_DEFAULT (不被国产系统折叠)，同时关掉声音和震动
          const channel = new NotificationChannel(CHANNEL_ID, '轨迹后台记录', 3);
          plus.android.invoke(channel, 'enableVibration', false);
          plus.android.invoke(channel, 'setSound', null, null);
          plus.android.invoke(nm, 'createNotificationChannel', channel);
          builder = new Builder(main, CHANNEL_ID);
        } else {
          builder = new Builder(main);
        }

        const appInfo = plus.android.invoke(main, 'getApplicationInfo');
        const iconId = plus.android.getAttribute(appInfo, 'icon');
        const pkg = plus.android.invoke(main, 'getPackageName');
        const pmgr = plus.android.invoke(main, 'getPackageManager');
        const launchIntent = plus.android.invoke(pmgr, 'getLaunchIntentForPackage', pkg);
        const flags = sdkInt >= 23 ? (0x08000000 | 0x04000000) : 0x08000000;
        const pi = plus.android.invoke(PendingIntent, 'getActivity', main, 0, launchIntent, flags);

        plus.android.invoke(builder, 'setSmallIcon', iconId);
        plus.android.invoke(builder, 'setShowWhen', false);
                plus.android.invoke(
                  builder,
                  'setContentTitle',
                  `📍 轨迹点: ${this.points} 个\u3000\u3000\u3000⏱️ 时长: ${this.duration}`
                );
        plus.android.invoke(builder, 'setOngoing', true);
        plus.android.invoke(builder, 'setAutoCancel', false);
        plus.android.invoke(builder, 'setOnlyAlertOnce', true);
        if (pi) {
          plus.android.invoke(builder, 'setContentIntent', pi);
        }

        const notif = plus.android.invoke(builder, 'build');
        // 锁死 FLAG_ONGOING_EVENT (0x02) | FLAG_NO_CLEAR (0x20)，防止被手动划掉或一键清理
        const oldFlags = plus.android.getAttribute(notif, 'flags') || 0;
        plus.android.setAttribute(notif, 'flags', oldFlags | 0x00000002 | 0x00000020);

        plus.android.invoke(nm, 'notify', NOTIF_ID, notif);
      } catch (e) {
        if (!this.notifErrorShown) {
          this.notifErrorShown = true;
          console.error('BgKeepAlive Notif Error:', e);
          uni.showToast({ title: '通知栏异常: ' + e, icon: 'none', duration: 3000 });
        }
      }
      // #endif
    }
  }
};
</script>

<style scoped>
.keepalive-bar {
  background-color: #141418;
  border: 1px solid #27272f;
  border-radius: 12rpx;
  padding: 16rpx 22rpx;
  margin-bottom: 24rpx;
  display: flex;
  align-items: center;
  justify-content: space-between;
}
.ka-left {
  display: flex;
  align-items: center;
}
.ka-dot {
  width: 14rpx;
  height: 14rpx;
  border-radius: 50%;
  margin-right: 12rpx;
}
.ka-ok {
  background-color: #22c55e;
  box-shadow: 0 0 10rpx #22c55e;
}
.ka-warn {
  background-color: #facc15;
  box-shadow: 0 0 10rpx #facc15;
}
.ka-text {
  font-size: 23rpx;
  color: #d4d4d8;
}
.ka-action {
  font-size: 23rpx;
  color: #38bdf8;
  font-weight: bold;
}
</style>