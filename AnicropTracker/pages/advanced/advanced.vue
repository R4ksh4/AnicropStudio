<template>
  <view class="container">
    <view class="card">
      <text class="card-title">🧪 开发者测试工具</text>
      <text class="card-desc">用于在模拟器或室内无卫星环境下，快速生成一批带时间戳的模拟轨迹点，测试 GPX 导出与 PC 端时间轴对撞。</text>

      <button
        class="btn-mock"
        :disabled="isMockRunning"
        @click="startMockWalk"
      >
        {{ isMockRunning ? `⏳ 正在写入 (${mockDone}/30)...` : '🎮 启动模拟测试（30 张 · 1 秒完成）' }}
      </button>

      <view class="info-row">
        <text class="info-lbl">模拟时间区间:</text>
        <text class="info-val">2026-08-11 12:22 ~ 12:34</text>
      </view>
      <view class="info-row">
        <text class="info-lbl">当前本地缓存点数:</text>
        <text class="info-val">{{ savedCount }} 个</text>
      </view>
    </view>
  </view>
</template>

<script>
export default {
  data() {
    return {
      isMockRunning: false,
      mockDone: 0,
      mockTimerId: null,
      savedCount: 0
    };
  },
  onShow() {
    const cached = uni.getStorageSync('anicrop_saved_track');
    this.savedCount = Array.isArray(cached) ? cached.length : 0;
  },
  onUnload() {
    if (this.mockTimerId) {
      clearTimeout(this.mockTimerId);
      this.mockTimerId = null;
    }
  },
  methods: {
    startMockWalk() {
      if (this.isMockRunning) return;
      this.isMockRunning = true;
      this.mockDone = 0;

      const photoCount = 30;
      const mockStart = new Date(2026, 7, 11, 12, 22, 0, 0).getTime();
      const mockEnd = new Date(2026, 7, 11, 12, 34, 0, 0).getTime();
      const rangeSec = Math.floor((mockEnd - mockStart) / 1000);
      const randomSeconds = new Set();

      while (randomSeconds.size < photoCount - 2) {
        randomSeconds.add(Math.floor(Math.random() * (rangeSec - 1)) + 1);
      }
      const mockTimes = [
        mockStart,
        ...Array.from(randomSeconds)
          .sort((a, b) => a - b)
          .map((seconds) => mockStart + seconds * 1000),
        mockEnd
      ];

      let baseLat = 31.192500;
      let baseLon = 121.302200;
      let baseAlt = 12.5;
      let mockIndex = 0;
      const points = [];
      const realRunStart = Date.now();

      const emitNextPoint = () => {
        baseLat += (Math.random() * 0.00008 - 0.00002);
        baseLon += (Math.random() * 0.00008 - 0.00001);
        baseAlt += (Math.random() * 0.4 - 0.2);

        points.push({
          t: mockTimes[mockIndex],
          lat: baseLat,
          lon: baseLon,
          alt: baseAlt,
          acc: 4.5
        });
        mockIndex++;
        this.mockDone = mockIndex;

        if (mockIndex >= photoCount) {
          this.mockTimerId = null;
          this.isMockRunning = false;
          uni.setStorageSync('anicrop_saved_track', points);
          this.savedCount = points.length;
          uni.showModal({
            title: '模拟生成完成',
            content: `已生成 ${points.length} 个模拟轨迹点并写入缓存，返回主页即可导出或传输。`,
            confirmText: '返回主页',
            cancelText: '留在此页',
            success: (res) => {
              if (res.confirm) {
                uni.navigateBack();
              }
            }
          });
          return;
        }

        const targetElapsed = Math.floor(mockIndex * 1000 / photoCount);
        const delay = Math.max(0, targetElapsed - (Date.now() - realRunStart));
        this.mockTimerId = setTimeout(emitNextPoint, delay);
      };

      this.mockTimerId = setTimeout(emitNextPoint, 0);
    }
  }
};
</script>

<style scoped>
.container {
  min-height: 100vh;
  background-color: #09090b;
  color: #f4f4f5;
  padding: 32rpx;
  box-sizing: border-box;
}
.card {
  background-color: #141418;
  border: 1px solid #27272f;
  border-radius: 20rpx;
  padding: 32rpx;
  display: flex;
  flex-direction: column;
  gap: 20rpx;
}
.card-title {
  font-size: 32rpx;
  font-weight: bold;
  color: #38bdf8;
}
.card-desc {
  font-size: 24rpx;
  color: #a1a1aa;
  line-height: 1.5;
}
.btn-mock {
  width: 100%;
  background-color: #312e81;
  color: #e0e7ff;
  border: 1px solid #4338ca;
  font-size: 28rpx;
  font-weight: bold;
  padding: 20rpx;
  border-radius: 14rpx;
  margin-top: 8rpx;
}
.info-row {
  display: flex;
  justify-content: space-between;
  font-size: 24rpx;
  padding-top: 8rpx;
  border-top: 1px solid #27272a;
}
.info-lbl {
  color: #71717a;
}
.info-val {
  color: #e4e4e7;
  font-family: monospace;
}
</style>