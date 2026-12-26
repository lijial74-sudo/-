/**
 * 大肥鱼海屿手账活体桌宠引擎（v4 潮汐小岛 + 透明 WebM 双缓冲动画版）
 * 深度参考开源项目 PC2005-cloud/dsh-pet、UNICUS1221/dsh-desktop-pet、lilulj/dsh-dafeiyu-pet（均为 MIT 协议）
 * 严格遵循 Caddy CSP：零外链、零内存对象 URL、零内联事件属性
 *
 * 核心特性：
 * - 海屿舞台支持抛物线跳跃和拖拽出游
 * - A/B 双 <video> 缓冲零闪烁无缝切换 33 段透明 VP9 动作动画（Safari/iOS WebKit 自动降级静态立绘防黑底，同样支持跳跃）
 * - 连戳情绪升级链（元气挥手 -> 开心跃动/挠痒笑 -> 害羞惊讶 -> 番茄红气泡傲娇生气）
 * - 完整三段式睡眠状态机（入睡 -> 循环打呼噜+Zzz+梦话 -> 轻戳拒醒 -> 揉眼起床）
 * - 过阻尼弹簧拖拽悬空（drag_hang）+ 抛掷速度倾斜（flightTilt）+ 撞墙眩晕（impact_dizzy）+ Q 弹回弹
 */
(() => {
  'use strict';

  const STORAGE_KEY = 'dafeiyu.petMode';
  const SOUND_STORAGE_KEY = 'dafeiyu.petSound';
  const SQ_DURATION_MS = 440;
  const SQ_DEFAULT_DEPTH = 0.16;
  const WALK_SPEED_PX = 215;
  const WALK_MIN_MS = 480;
  const WALK_MAX_MS = 1650;
  const AUTO_SLEEP_IDLE_MS = 180000; // 3 分钟无操作自动打瞌睡

  const $ = (id) => document.getElementById(id);

  // 从已渲染的静态立绘 src 提取 ?v=__ASSET_VERSION__ 缓存后缀
  const initSpriteSrc = $('pet-sprite')?.getAttribute('src') || '/assets/mascot_front.png';
  const vQuery = initSpriteSrc.includes('?') ? '?' + initSpriteSrc.split('?')[1] : '';
  const SPRITES = {
    front: `/assets/mascot_front.png${vQuery}`,
    side: `/assets/mascot_side.png${vQuery}`,
    back: `/assets/mascot_back.png${vQuery}`,
  };

  function clipUrl(clipKey) {
    return `/assets/pet/${clipKey}.webm${vQuery}`;
  }

  // 预留自定义专属离岛 / 归岛视频切片挂槽（放入 dafeiyu_lite/web_assets/pet/ 并填入同名 key 即可无缝接管）
  const OPTIONAL_CUSTOM_CLIPS = {
    climb_out: null,
    jump_in: null,
  };

  // 参考 dsh-pet/src/client/pet/animation/media.ts：Safari/iOS WebKit 会丢弃 VP9 alpha 导致黑底，必须精准识别并优雅降级
  function supportsWebmAlpha() {
    if (prefersReducedMotion()) return false;
    const ua = navigator.userAgent || '';
    if (/iPhone|iPad|iPod/i.test(ua)) return false;
    const isChromiumOrFirefox = /Chrome|Chromium|Edg|OPR|Firefox/i.test(ua);
    if (!isChromiumOrFirefox) {
      const isMac = /Mac/i.test(navigator.platform || ua);
      if (isMac || /Safari/i.test(ua)) return false;
    }
    const probe = document.createElement('video');
    return typeof probe.canPlayType === 'function' && probe.canPlayType('video/webm; codecs="vp9"') !== '';
  }

  function prefersReducedMotion() {
    return Boolean(window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches);
  }

  function isMobileViewport() {
    return window.innerWidth <= 650;
  }

  function pickOne(list, avoid = null) {
    if (!list || !list.length) return '';
    if (list.length === 1) return list[0];
    const pool = avoid !== null ? list.filter((x) => x !== avoid) : list;
    const arr = pool.length ? pool : list;
    return arr[Math.floor(Math.random() * arr.length)];
  }

  /* ==================== 精选动作池与颜文字台词库 ==================== */
  const KAOMOJI = [' (｡•̀ᴗ-)✧', ' (≧◡≦)', ' (๑•̀ㅂ•́)و✧', ' (´▽`ʃ♡ƪ)', ' ヾ(≧▽≦*)o', ' (｡･ω･｡)ﾉ♡'];
  function maybeKaomoji(text, prob = 0.5) {
    if (!text || Math.random() > prob) return text;
    return text + pickOne(KAOMOJI);
  }

  const PERFORM_ACTS = [
    { clip: 'act_token', fx: 'sparkle', lines: ['啊呜啊呜，偷偷啃两口多余的 Token~', '今天的 Token 味道脆脆的，真香！'] },
    { clip: 'act_rubik', fx: 'note', lines: ['拧魔方锻炼脑瓜中，待会回答群友更快~', '这一面马上就拼好啦，别催本鱼！'] },
    { clip: 'act_bubble', fx: 'splash', lines: ['咕噜咕噜吐个深海大泡泡~', '吹一串泡泡给海屿手账加点海风味！'] },
    { clip: 'act_dance', fx: 'heart', lines: ['海屿女仆的即兴小圆舞曲，掌声在哪里~', '裙摆转起来！本鱼今天也是满分女仆！'] },
    { clip: 'act_code', fx: 'note', lines: ['哒哒哒……帮主人偷偷巡检一行配置~', '认真敲键盘中，Bug 统统退散！'] },
    { clip: 'act_tail', fx: 'splash', lines: ['啪嗒啪嗒！甩甩鲸鱼小尾巴活动筋骨~', '别看我坐着，小尾巴可精神着呢！'] },
    { clip: 'act_curtsy', fx: 'sparkle', lines: ['欢迎回到肥鱼海屿手账，随时听候差遣~', '优雅的女仆屈膝礼，今天也请多关照！'] },
    { clip: 'act_stretch', fx: 'note', lines: ['呼哇——伸个超大懒腰，充电 100%！', '久坐要舒展一下，主人也记得喝口水哦~'] },
  ];

  const MOVE_STYLES = [
    { clip: 'move_run', label: '开心小跑', speed: 235 },
    { clip: 'move_crab', label: '螃蟹横行', speed: 165 },
    { clip: 'move_float', label: '漂浮踏步', speed: 195 },
  ];

  const ROAM_LINES = [
    '踩着浪花出来溜达一圈，活动下鲸鱼尾巴~',
    '巡逻一下海屿手账，顺便看看配额还够不够！',
    '机房那边凉凉的，本鱼去海边散散步~',
    '群里刚才好像安静下来了，本鱼先逛两步！',
    '换个姿势看风景，一会儿跳回小岛守着！',
  ];

  const POKE_TIER1 = [
    { clip: 'click_wave', fx: 'sparkle', text: '嗨呀主人！我在小岛上认真值班呢~' },
    { clip: 'click_jump', fx: 'heart', text: '嘿嘿，水花溅起来啦，被主人点名好开心！' },
    { clip: 'click_tickle', fx: 'heart', text: '哈哈哈别戳玻璃啦，好痒好痒~' },
  ];

  const POKE_TIER2 = [
    { clip: 'click_shy', fx: 'heart', text: '呜哇！再戳呆毛本鱼就要害羞冒烟啦~' },
    { clip: 'click_shy', fx: 'sparkle', text: '软乎乎的吧？不许一直戳我的鲸鱼耳朵啦！' },
  ];

  const POKE_TIER3 = [
    { clip: 'click_tsundere', fx: 'alert', text: '哼！戳这么多下是要加薪水（Token）的！' },
    { clip: 'click_tsundere', fx: 'alert', text: '喂喂！再戳本鱼可要叉腰生气了哦！！' },
    { clip: 'click_tsundere', fx: 'alert', text: '不理你啦！除非给我看新表情包才原谅你！' },
  ];

  const SLEEP_START_LINES = ['好困呀……先在小岛上眯一会儿~', '水波晃晃的好助眠，本鱼先打个小盹哦…'];
  const SLEEP_REFUSE_LINES = ['唔……我在睡觉，再让我眯五分钟嘛……', '呼……呼……（装作没听见主人在戳）', 'zzZ……Token 放枕头边就好……'];
  const SLEEP_DREAM_LINES = ['zzZ……好多亮晶晶的小鱼干和无限配额……', '呼呜……梦里群友都在夸我可爱……', '唔嗯……海浪声好舒服呀……'];
  const SLEEP_END_LINES = ['唔……睡饱啦！大肥鱼满血复活！', '揉揉眼睛醒来咯，随时准备陪主人干活！'];

  /* ==================== 纯 Web Audio API 轻量萌系水滴音效 ==================== */
  let audioCtx = null;
  function playCuteSound(kind = 'tap') {
    if (!petState.soundEnabled || prefersReducedMotion()) return;
    try {
      const Ctx = window.AudioContext || window.webkitAudioContext;
      if (!Ctx) return;
      if (!audioCtx) audioCtx = new Ctx();
      if (audioCtx.state === 'suspended') audioCtx.resume().catch(() => {});
      const now = audioCtx.currentTime;
      const osc = audioCtx.createOscillator();
      const gain = audioCtx.createGain();
      osc.connect(gain);
      gain.connect(audioCtx.destination);

      if (kind === 'bonk') {
        osc.type = 'triangle';
        osc.frequency.setValueAtTime(240, now);
        osc.frequency.exponentialRampToValueAtTime(110, now + 0.09);
        gain.gain.setValueAtTime(0.08, now);
        gain.gain.exponentialRampToValueAtTime(0.001, now + 0.1);
        osc.start(now);
        osc.stop(now + 0.11);
      } else if (kind === 'splash') {
        // 柔和清脆水花“扑通”音效
        osc.type = 'sine';
        osc.frequency.setValueAtTime(340, now);
        osc.frequency.exponentialRampToValueAtTime(680, now + 0.07);
        osc.frequency.exponentialRampToValueAtTime(420, now + 0.15);
        gain.gain.setValueAtTime(0.045, now);
        gain.gain.exponentialRampToValueAtTime(0.001, now + 0.17);
        osc.start(now);
        osc.stop(now + 0.18);
      } else if (kind === 'pop') {
        osc.type = 'sine';
        osc.frequency.setValueAtTime(520, now);
        osc.frequency.exponentialRampToValueAtTime(880, now + 0.065);
        gain.gain.setValueAtTime(0.06, now);
        gain.gain.exponentialRampToValueAtTime(0.001, now + 0.075);
        osc.start(now);
        osc.stop(now + 0.08);
      } else {
        // 经典萌系水滴“啵啾”声
        osc.type = 'sine';
        osc.frequency.setValueAtTime(460, now);
        osc.frequency.exponentialRampToValueAtTime(760, now + 0.055);
        gain.gain.setValueAtTime(0.055, now);
        gain.gain.exponentialRampToValueAtTime(0.001, now + 0.065);
        osc.start(now);
        osc.stop(now + 0.07);
      }
    } catch {
      // 浏览器未解锁音频或无设备时静默忽略
    }
  }

  /* ==================== 全局运行状态 ==================== */
  const petState = {
    enabled: true,
    soundEnabled: true,
    useVideo: false,
    videoReady: false,
    videoFailCount: 0,
    activeTab: 'overview',
    mode: 'seated', // 'seated' | 'walking' | 'reacting' | 'dragging' | 'thrown'
    seatHost: 'hero', // 'hero' | 'dock'
    sleepPhase: null, // null | 'start' | 'loop' | 'end'
    sleepRefuseCount: 0,
    facing: 1, // 1 = 默认正面/朝左，-1 = 水平镜像朝右
    x: 0,
    y: 0,
    vx: 0,
    vy: 0,
    tiltDeg: 0,
    walkRaf: null,
    walkToken: 0,
    throwRaf: null,
    tiltRaf: null,
    tiltToken: 0,
    dragRaf: null,
    squashRaf: null,
    squashToken: 0,
    bubbleTimer: null,
    returnTimer: null,
    autonomyTimer: null,
    sleepZzzTimer: null,
    sleepDreamTimer: null,
    scrollRaf: null,
    busyReaction: false,
    hopping: false,
    tapStreak: 0,
    lastTapAt: 0,
    lastInteractionAt: Date.now(),
    lastPerformClip: '',
    lastQuotaReportAt: 0,
    quotaInfo: null,
    dragInfo: null,
    menuOpen: false,
  };

  /* ==================== A/B 双 <video> 无缝缓冲播放器 ==================== */
  const player = {
    front: 0,
    gen: 0,
    currentClip: '',
    currentLoop: false,
    onEnded: null,
    fallbackTimer: null,
    videos() {
      return [$('pet-video-a'), $('pet-video-b')];
    },
    frontEl() {
      return this.videos()[this.front] || null;
    },
    play(clipKey, { loop = false, onEnded = null, forceRestart = false } = {}) {
      if (!petState.useVideo) {
        // 静态降级模式下用短定时模拟一次性动作结束回调
        clearTimeout(this.fallbackTimer);
        this.currentClip = clipKey;
        this.currentLoop = loop;
        this.onEnded = onEnded;
        if (!loop && onEnded) {
          this.fallbackTimer = setTimeout(() => {
            if (this.currentClip === clipKey) {
              const cb = this.onEnded;
              this.onEnded = null;
              cb?.();
            }
          }, 1800);
        }
        return;
      }

      if (!forceRestart && this.currentClip === clipKey && this.currentLoop && loop && petState.videoReady) {
        this.onEnded = onEnded;
        return;
      }

      const vids = this.videos();
      const targetIdx = this.front === 0 ? 1 : 0;
      const incoming = vids[targetIdx];
      const outgoing = vids[this.front];
      if (!incoming) return;

      const swapGen = ++this.gen;
      this.currentClip = clipKey;
      this.currentLoop = loop;
      this.onEnded = onEnded;
      clearTimeout(this.fallbackTimer);

      const url = clipUrl(clipKey);
      let settled = false;

      const commitSwap = () => {
        if (settled || this.gen !== swapGen) return;
        settled = true;
        clearTimeout(this.fallbackTimer);
        incoming.removeEventListener('loadeddata', commitSwap);
        incoming.removeEventListener('canplay', commitSwap);
        incoming.removeEventListener('error', onErr);

        incoming.loop = loop;
        incoming.muted = true;
        incoming.playsInline = true;
        try {
          incoming.currentTime = 0;
        } catch {}

        incoming.onended = loop
          ? null
          : () => {
              if (this.front !== targetIdx || this.gen !== swapGen) return;
              const cb = this.onEnded;
              this.onEnded = null;
              cb?.();
            };

        incoming.classList.add('is-front');
        if (outgoing && outgoing !== incoming) {
          outgoing.classList.remove('is-front');
          outgoing.onended = null;
          setTimeout(() => {
            if (outgoing !== this.frontEl()) {
              outgoing.pause();
            }
          }, 170);
        }

        this.front = targetIdx;
        if (!petState.videoReady) {
          petState.videoReady = true;
          syncStoolVisuals();
        }
        petState.videoFailCount = 0;
        incoming.play().catch(() => {
          // 自动播放受限时保持静帧，用户首次点击后恢复
        });
      };

      const onErr = () => {
        if (settled || this.gen !== swapGen) return;
        settled = true;
        clearTimeout(this.fallbackTimer);
        incoming.removeEventListener('loadeddata', commitSwap);
        incoming.removeEventListener('canplay', commitSwap);
        incoming.removeEventListener('error', onErr);
        const pendingCb = !loop ? this.onEnded : null;
        this.onEnded = null;
        petState.videoFailCount += 1;
        if (petState.videoFailCount >= 4) {
          enableFallbackMode();
          if (pendingCb) pendingCb();
          return;
        }
        if (pendingCb) {
          // 防止一次性状态机（如 sleep_start / sleep_end / performAct）因片段加载失败而永久卡死
          pendingCb();
          return;
        }
        if (clipKey !== 'idle_breathe') {
          this.play('idle_breathe', { loop: true });
        }
      };

      incoming.pause();
      incoming.onended = null;
      incoming.loop = loop;
      incoming.muted = true;
      incoming.playsInline = true;
      incoming.addEventListener('loadeddata', commitSwap, { once: true });
      incoming.addEventListener('canplay', commitSwap, { once: true });
      incoming.addEventListener('error', onErr, { once: true });
      incoming.src = url;
      incoming.load();

      // 3.5 秒超时保护：网络卡顿时不阻塞后续交互
      this.fallbackTimer = setTimeout(() => {
        if (!settled && this.gen === swapGen) {
          if (incoming.readyState >= 2) commitSwap();
          else onErr();
        }
      }, 3500);
    },
  };

  function enableFallbackMode() {
    petState.useVideo = false;
    petState.videoReady = false;
    $('pet-actor')?.classList.add('fallback-mode');
    syncStoolVisuals();
  }

  /* ==================== 几何边界与双小板凳精准锚定 ==================== */
  function getPlayBounds() {
    const halfW = isMobileViewport() ? 48 : 68;
    const bodyH = isMobileViewport() ? 105 : 138;
    const minX = 14 + halfW;
    const maxX = Math.max(minX + 40, window.innerWidth - halfW - 18);
    const minY = Math.max(bodyH + 24, 136);
    const maxY = Math.max(minY + 40, window.innerHeight - (window.innerWidth <= 900 ? 94 : 18));
    return { minX, maxX, minY, maxY };
  }

  function clampPosition(x, y) {
    const b = getPlayBounds();
    return {
      x: Math.max(b.minX, Math.min(b.maxX, x)),
      y: Math.max(b.minY, Math.min(b.maxY, y)),
    };
  }

  function getTopbarBottom() {
    const topbar = document.querySelector('.topbar');
    if (!topbar) return 56;
    const r = topbar.getBoundingClientRect();
    return r.height > 0 ? Math.max(48, Math.ceil(r.bottom)) : 56;
  }

  function isHeroStoolVisible() {
    if (petState.activeTab === 'cognition') return false;
    const heroAnchor = $('hero-stool-anchor');
    if (!heroAnchor) return false;
    const rect = heroAnchor.getBoundingClientRect();
    if (rect.width <= 0 || rect.height <= 0) return false;
    const topbarBottom = getTopbarBottom();
    // 角色头部超出舞台，滚近顶栏时提前切换到左下角随行小岛
    return rect.top >= topbarBottom + 8 && rect.bottom <= window.innerHeight + 24;
  }

  function isCognitionStageVisible() {
    if (petState.activeTab !== 'cognition') return false;
    const cogAnchor = $('cognition-stool-anchor');
    if (!cogAnchor) return false;
    const rect = cogAnchor.getBoundingClientRect();
    if (rect.width <= 0 || rect.height <= 0) return false;
    const topbarBottom = getTopbarBottom();
    return rect.bottom >= topbarBottom + 90 && rect.top <= window.innerHeight - 60;
  }

  function getActiveStoolKey() {
    if (isCognitionStageVisible()) return 'cognition';
    return isHeroStoolVisible() ? 'hero' : 'dock';
  }

  function getAnchorEl(which) {
    if (which === 'cognition') return $('cognition-stool-anchor');
    if (which === 'hero') return $('hero-stool-anchor');
    return $('dock-stool-anchor');
  }

  function getIslandGeometry(which) {
    const anchor = getAnchorEl(which);
    if (which === 'cognition') {
      const sr = anchor?.getBoundingClientRect();
      if (sr && sr.width > 0 && sr.height > 0) {
        const seatX = sr.left + sr.width * 0.5;
        const seatY = sr.top + sr.height * 0.88;
        return {
          rect: sr,
          width: sr.width,
          height: sr.height,
          seatX,
          seatY,
          exitPoint(preferredDir = 1) {
            const b = getPlayBounds();
            const dir = preferredDir >= 0 ? 1 : -1;
            const offset = Math.max(sr.width * 0.52, 118);
            const rawX = seatX + dir * offset;
            const clampedX = Math.max(b.minX, Math.min(b.maxX, rawX));
            return { x: clampedX, y: Math.max(b.minY, Math.min(b.maxY, seatY + 4)), dir };
          },
        };
      }
    }
    const backSvg = anchor?.querySelector('.islet-art');
    const sr = backSvg?.getBoundingClientRect();
    if (sr && sr.width > 0 && sr.height > 0) {
      const seatX = sr.left + sr.width * 0.5;
      const seatY = sr.top + sr.height * 0.80;
      return {
        rect: sr,
        width: sr.width,
        height: sr.height,
        seatX,
        seatY,
        exitPoint(preferredDir = 1) {
          const b = getPlayBounds();
          const dir = preferredDir >= 0 ? 1 : -1;
          const offset = Math.max(sr.width * 0.68, 92);
          const rawX = seatX + dir * offset;
          const clampedX = Math.max(b.minX, Math.min(b.maxX, rawX));
          if (Math.abs(clampedX - seatX) < sr.width * 0.42) {
            const altX = Math.max(b.minX, Math.min(b.maxX, seatX - dir * offset));
            return { x: altX, y: Math.max(b.minY, Math.min(b.maxY, seatY + 4)), dir: -dir };
          }
          return { x: clampedX, y: Math.max(b.minY, Math.min(b.maxY, seatY + 4)), dir };
        },
      };
    }
    const fallbackX = which === 'hero' ? window.innerWidth - 180 : (window.innerWidth > 900 ? 310 : 74);
    const fallbackY = which === 'hero' ? 250 : window.innerHeight - 36;
    const width = which === 'hero' ? 194 : 132;
    const height = which === 'hero' ? 131 : 89;
    return {
      rect: { left: fallbackX - width / 2, top: fallbackY - height * 0.80, width, height },
      width,
      height,
      seatX: fallbackX,
      seatY: fallbackY,
      exitPoint(preferredDir = 1) {
        const b = getPlayBounds();
        const dir = preferredDir >= 0 ? 1 : -1;
        return {
          x: Math.max(b.minX, Math.min(b.maxX, fallbackX + dir * 112)),
          y: Math.max(b.minY, Math.min(b.maxY, fallbackY + 4)),
          dir,
        };
      },
    };
  }

  function getStoolSeatPoint(which) {
    const g = getIslandGeometry(which);
    return { x: g.seatX, y: g.seatY };
  }

  function setActorSizeClass(sizeMode) {
    const actor = $('pet-actor');
    if (!actor) return;
    actor.classList.remove('size-hero', 'size-dock', 'size-roam', 'size-cognition');
    actor.classList.add(`size-${sizeMode}`);
  }

  function syncDutyIndicators() {
    const badge = $('duty-pet-state');
    const walkBtn = $('btn-duty-pet-walk');
    const sleepBtn = $('btn-duty-pet-sleep');
    const toggleBtn = $('btn-pet-toggle');
    const toggleDot = $('pet-toggle-dot');
    const toggleLabel = $('pet-toggle-label');
    const menuRoam = $('pet-menu-roam');
    const menuSleep = $('pet-menu-sleep');
    const menuSound = $('pet-menu-sound');
    const menuMood = $('pet-menu-mood');

    if (toggleBtn && toggleDot && toggleLabel) {
      toggleBtn.className = `badge pet-toggle-btn ${petState.enabled ? 'ok' : ''}`;
      toggleDot.className = `dot ${petState.enabled ? 'ok' : 'off'}`;
      toggleLabel.textContent = petState.enabled ? '肥鱼漫步' : '岛上休息';
      toggleBtn.setAttribute('aria-pressed', String(petState.enabled));
    }

    if (badge) {
      if (petState.sleepPhase) {
        badge.className = 'badge gemini';
        badge.textContent = '岛上打瞌睡中 zzZ';
      } else if (!petState.enabled) {
        badge.className = 'badge';
        badge.textContent = '岛上休息（已关自动漫步）';
      } else if (petState.mode === 'seated') {
        badge.className = 'badge ok';
        badge.textContent = petState.videoReady ? '海岛值班中' : '在小岛上值班';
      } else if (petState.mode === 'walking') {
        badge.className = 'badge gemini';
        badge.textContent = petState.hopping ? '正在踏浪' : '海边漫步中';
      } else if (petState.mode === 'dragging' || petState.mode === 'thrown') {
        badge.className = 'badge warn';
        badge.textContent = '被主人拎起来啦';
      } else {
        badge.className = 'badge claude';
        badge.textContent = '正在陪伴操作表演中';
      }
    }

    if (walkBtn) walkBtn.textContent = petState.mode === 'seated' ? '叫她逛逛' : '叫回小岛';
    if (sleepBtn) sleepBtn.textContent = petState.sleepPhase ? '叫醒肥鱼' : '哄她打盹';
    const cogSleepBtn = $('btn-cog-pet-sleep');
    if (cogSleepBtn) cogSleepBtn.textContent = petState.sleepPhase ? '叫醒肥鱼' : '哄她打盹';
    if (menuRoam) menuRoam.textContent = petState.mode === 'seated' ? '跳下小岛溜达一圈' : '跳回小岛';
    if (menuSleep) menuSleep.textContent = petState.sleepPhase ? '轻轻叫醒大肥鱼' : '哄大肥鱼打个盹';
    if (menuSound) menuSound.textContent = `点击萌音效：${petState.soundEnabled ? '开' : '关'}`;
    if (menuMood) {
      if (petState.sleepPhase) {
        menuMood.className = 'badge gemini';
        menuMood.textContent = '梦乡充电中';
      } else if (petState.tapStreak >= 6) {
        menuMood.className = 'badge warn';
        menuMood.textContent = '傲娇炸毛中';
      } else if (petState.tapStreak >= 3) {
        menuMood.className = 'badge claude';
        menuMood.textContent = '害羞脸红中';
      } else {
        menuMood.className = 'badge ok';
        menuMood.textContent = '元气值 100%';
      }
    }
  }

  function syncStoolVisuals() {
    const activeKey = getActiveStoolKey();
    petState.seatHost = activeKey;
    const heroAnchor = $('hero-stool-anchor');
    const cogAnchor = $('cognition-stool-anchor');
    const dockWrap = $('dock-stool');
    const dockAnchor = $('dock-stool-anchor');
    const actor = $('pet-actor');
    const backdropOpen = Boolean($('backdrop')?.classList.contains('open'));
    const seated = petState.mode === 'seated';
    const hosting = seated || petState.hopping;
    const videoHosted = hosting && petState.useVideo && petState.videoReady;
    const activeSeatedKey = hosting ? activeKey : '';

    if (dockWrap) {
      const showDock = activeKey === 'dock' && !backdropOpen;
      dockWrap.inert = !showDock;
      dockWrap.classList.toggle('active', showDock);
      dockWrap.setAttribute('aria-hidden', String(!showDock));
    }

    if (heroAnchor) {
      heroAnchor.classList.toggle('is-seated', seated && activeKey === 'hero');
      heroAnchor.classList.toggle('is-away', !hosting && activeKey === 'hero');
      heroAnchor.classList.toggle('is-video-hosted', videoHosted && activeKey === 'hero');
      heroAnchor.classList.toggle('is-relocated', activeKey !== 'hero');
    }
    if (cogAnchor) {
      cogAnchor.classList.toggle('is-seated', seated && activeKey === 'cognition');
      cogAnchor.classList.toggle('is-away', !hosting && activeKey === 'cognition');
      cogAnchor.classList.toggle('is-video-hosted', videoHosted && activeKey === 'cognition');
      cogAnchor.classList.toggle('is-relocated', activeKey !== 'cognition');
    }
    if (dockAnchor) {
      dockAnchor.classList.toggle('is-seated', seated && activeKey === 'dock');
      dockAnchor.classList.toggle('is-away', !hosting && activeKey === 'dock');
      dockAnchor.classList.toggle('is-video-hosted', videoHosted && activeKey === 'dock');
      dockAnchor.classList.toggle('is-relocated', activeKey !== 'dock');
    }

    if (actor) {
      // 无论视频模式还是 Safari/降级静态坐姿，均保持 actor 容器可见以承载气泡与粒子特效；
      // 静态坐姿通过 .static-seat 隐藏内部视频/立绘与命中区，避免与小岛静态立绘重影
      const hideForBackdrop = seated && backdropOpen;
      const showActor = (!seated) || !hideForBackdrop;
      actor.classList.toggle('visible', showActor);
      actor.classList.toggle('is-seated', seated);
      actor.classList.toggle('static-seat', seated && !videoHosted);
      actor.classList.toggle('fallback-mode', !petState.useVideo);
      actor.setAttribute('aria-hidden', String(!showActor));
      if (hideForBackdrop) hideBubble();

      if (seated) {
        setActorSizeClass(activeSeatedKey || activeKey);
        const seatPt = getStoolSeatPoint(activeKey);
        petState.x = seatPt.x;
        petState.y = seatPt.y;
        renderActorTransform();
      } else if (!petState.hopping) {
        setActorSizeClass('roam');
      }
    }
    syncDutyIndicators();
  }

  function triggerStoolBounce(which) {
    const el = getAnchorEl(which);
    if (!el || prefersReducedMotion()) return;
    el.classList.remove('stool-bounce');
    void el.offsetWidth;
    el.classList.add('stool-bounce');
    setTimeout(() => el.classList.remove('stool-bounce'), 420);
  }

  /* ==================== 渲染、精灵兜底、飞行倾斜与 Q 弹曲线 ==================== */
  function setSprite(pose) {
    const img = $('pet-sprite');
    if (img && SPRITES[pose]) img.src = SPRITES[pose];
  }

  function setPoseClass(clsName) {
    const body = $('pet-body');
    if (!body) return;
    body.classList.remove('is-walking', 'pose-hop', 'pose-peek', 'pose-work', 'pose-celebrate', 'pose-startle', 'pose-dangle');
    if (clsName) body.classList.add(clsName);
  }

  function renderActorTransform() {
    const actor = $('pet-actor');
    const body = $('pet-body');
    if (!actor || !body) return;
    actor.style.left = `${Math.round(petState.x)}px`;
    actor.style.top = `${Math.round(petState.y)}px`;
    body.style.setProperty('--pet-face', String(petState.facing));
    body.style.setProperty('--pet-tilt', `${petState.tiltDeg.toFixed(2)}deg`);
    adjustBubblePosition();
  }

  function setTiltDeg(deg) {
    petState.tiltDeg = Math.max(-28, Math.min(28, deg));
    $('pet-body')?.style.setProperty('--pet-tilt', `${petState.tiltDeg.toFixed(2)}deg`);
  }

  function restTiltSmooth() {
    petState.tiltToken += 1;
    const token = petState.tiltToken;
    if (petState.tiltRaf !== null) {
      cancelAnimationFrame(petState.tiltRaf);
      petState.tiltRaf = null;
    }
    if (Math.abs(petState.tiltDeg) < 0.25) {
      setTiltDeg(0);
      return;
    }
    let last = performance.now();
    const step = (now) => {
      if (petState.tiltToken !== token) return;
      const dt = Math.min(0.05, Math.max(0.004, (now - last) / 1000));
      last = now;
      const next = petState.tiltDeg * Math.exp(-10 * dt);
      if (Math.abs(next) < 0.2) {
        setTiltDeg(0);
        petState.tiltRaf = null;
        return;
      }
      setTiltDeg(next);
      petState.tiltRaf = requestAnimationFrame(step);
    };
    petState.tiltRaf = requestAnimationFrame(step);
  }

  function squashCurve(u, depth) {
    // 复刻 dsh-pet 阻尼正弦 Q 弹曲线
    if (u >= 1) return 1;
    const decay = Math.exp(-5.2 * u);
    const wave = Math.sin(u * Math.PI * 2.5);
    return 1 - depth * decay * wave;
  }

  function triggerSquash(depth = SQ_DEFAULT_DEPTH, targetEl = null) {
    const sitterId = petState.seatHost === 'cognition'
      ? 'cognition-stool-sitter'
      : (petState.seatHost === 'hero' ? 'hero-stool-sitter' : 'dock-stool-sitter');
    const el = targetEl || (petState.mode === 'seated' && !petState.videoReady
      ? $(sitterId)
      : $('pet-body'));
    if (!el || prefersReducedMotion()) return;
    petState.squashToken += 1;
    const token = petState.squashToken;
    if (petState.squashRaf !== null) {
      cancelAnimationFrame(petState.squashRaf);
      petState.squashRaf = null;
    }
    const t0 = performance.now();
    const step = () => {
      if (petState.squashToken !== token) return;
      const u = Math.min(1, (performance.now() - t0) / SQ_DURATION_MS);
      const sy = Math.max(0.72, Math.min(1.28, squashCurve(u, depth)));
      const sx = 1 / sy;
      el.style.setProperty('--pet-sq-x', sx.toFixed(4));
      el.style.setProperty('--pet-sq-y', sy.toFixed(4));
      if (u < 1) {
        petState.squashRaf = requestAnimationFrame(step);
      } else {
        petState.squashRaf = null;
        el.style.setProperty('--pet-sq-x', '1');
        el.style.setProperty('--pet-sq-y', '1');
      }
    };
    petState.squashRaf = requestAnimationFrame(step);
  }

  /* ==================== 手账气泡与粒子视觉特效 ==================== */
  function adjustBubblePosition() {
    const bubble = $('pet-bubble');
    const actor = $('pet-actor');
    if (!bubble || !bubble.classList.contains('show')) return;
    const halfW = Math.max(96, Math.round((bubble.offsetWidth || 190) * 0.5) + 12);
    const minLeft = 10 + halfW;
    const maxRight = window.innerWidth - halfW - 10;
    let shiftX = 0;
    if (petState.x < minLeft) shiftX = Math.round(minLeft - petState.x);
    else if (petState.x > maxRight) shiftX = Math.round(maxRight - petState.x);
    bubble.style.setProperty('--bubble-shift-x', `${shiftX}px`);

    const bubbleBottomOffset = actor ? parseFloat(getComputedStyle(actor).getPropertyValue('--pet-bubble-y')) || 136 : 136;
    const bubbleH = bubble.offsetHeight || 54;
    const topbarBottom = getTopbarBottom();
    const topEdge = petState.y - bubbleBottomOffset - bubbleH;
    const canFlipDown = petState.y + 34 + bubbleH < window.innerHeight - 12;
    bubble.classList.toggle('flip-down', topEdge < topbarBottom + 8 && canFlipDown);
  }

  function hideBubble() {
    clearTimeout(petState.bubbleTimer);
    $('pet-bubble')?.classList.remove('show', 'mood-angry', 'mood-sleep', 'mood-quota');
  }

  function say(text, durationMs = 3000, mood = '') {
    const bubble = $('pet-bubble');
    const textEl = $('pet-bubble-text');
    if (!bubble || !textEl || !text) return;
    clearTimeout(petState.bubbleTimer);
    textEl.textContent = text;
    bubble.classList.remove('mood-angry', 'mood-sleep', 'mood-quota');
    if (mood) bubble.classList.add(`mood-${mood}`);
    bubble.classList.add('show');
    adjustBubblePosition();
    if (durationMs > 0) {
      petState.bubbleTimer = setTimeout(() => {
        bubble.classList.remove('show');
      }, durationMs);
    }
  }

  const PARTICLE_SVGS = {
    sparkle: '<svg viewBox="0 0 24 24"><path d="M12 2l2.6 7.4L22 12l-7.4 2.6L12 22l-2.6-7.4L2 12l7.4-2.6Z" fill="#f2b245"/></svg>',
    heart: '<svg viewBox="0 0 24 24"><path d="M12 21s-7-4.5-9.2-8.7C1 8.8 3.2 5 6.8 5c2.1 0 3.9 1.2 5.2 3C13.3 6.2 15.1 5 17.2 5 20.8 5 23 8.8 21.2 12.3 19 16.5 12 21 12 21Z" fill="#ec6f96"/></svg>',
    splash: '<svg viewBox="0 0 24 24"><path d="M12 3c3.5 5 6 8.4 6 11.4a6 6 0 1 1-12 0C6 11.4 8.5 8 12 3Z" fill="#59a8ea"/></svg>',
    alert: '<svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="9.5" fill="#e0564a"/><path d="M12 7v6m0 3.5v.5" stroke="#fff" stroke-width="2.4" stroke-linecap="round"/></svg>',
    note: '<svg viewBox="0 0 24 24"><path d="M10 17.5a2.5 2.5 0 1 1-2-2.45V6l9-1.8v9.8a2.5 2.5 0 1 1-2-2.45V7.3l-5 1v9.2Z" fill="#2e6fb3"/></svg>',
    zzz: '<svg viewBox="0 0 24 24"><path d="M5 7h8l-8 8h8M14 11h5l-5 6h5" fill="none" stroke="#5393d8" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"/></svg>',
    coin: '<svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="9" fill="#f5c24c" stroke="#c88b19" stroke-width="1.8"/><path d="M12 7v10M9.5 10.2c0-1.1 1.1-1.8 2.5-1.8s2.5.7 2.5 1.7-1.1 1.6-2.5 1.9-2.5.8-2.5 1.9 1.1 1.8 2.5 1.8 2.5-.8 2.5-1.8" fill="none" stroke="#8a5a05" stroke-width="1.6" stroke-linecap="round"/></svg>',
  };

  function spawnParticles(kind = 'sparkle', count = 5) {
    if (prefersReducedMotion()) return;
    const layer = $('pet-fx-layer');
    if (!layer) return;
    const svgMarkup = PARTICLE_SVGS[kind] || PARTICLE_SVGS.sparkle;
    for (let i = 0; i < count; i++) {
      const node = document.createElement('span');
      node.className = 'pet-fx-item';
      const angle = (-Math.PI * 0.9) + (Math.PI * 0.8) * (count === 1 ? 0.5 : i / (count - 1)) + (Math.random() - 0.5) * 0.35;
      const dist = 32 + Math.random() * 42;
      const dx = Math.round(Math.cos(angle) * dist);
      const dy = Math.round(Math.sin(angle) * dist - 22);
      const rot = Math.round((Math.random() - 0.5) * 44);
      node.style.setProperty('--fx-dx', `${dx}px`);
      node.style.setProperty('--fx-dy', `${dy}px`);
      node.style.setProperty('--fx-rot', `${rot}deg`);
      node.innerHTML = svgMarkup;
      layer.appendChild(node);
      setTimeout(() => node.remove(), 780);
    }
  }

  /* ==================== 三段式睡眠状态机（参考 dsh-pet/sleep-machine.ts） ==================== */
  function clearSleepTimers() {
    clearInterval(petState.sleepZzzTimer);
    clearInterval(petState.sleepDreamTimer);
    petState.sleepZzzTimer = null;
    petState.sleepDreamTimer = null;
  }

  function enterSleep() {
    if (petState.sleepPhase || petState.mode === 'dragging' || petState.mode === 'thrown') return;
    closePetMenu();
    const startNow = () => {
      petState.sleepPhase = 'start';
      petState.sleepRefuseCount = 0;
      petState.busyReaction = false;
      syncDutyIndicators();
      say(pickOne(SLEEP_START_LINES), 3200, 'sleep');
      spawnParticles('zzz', 3);
      player.play('sleep_start', {
        loop: false,
        onEnded: () => {
          if (petState.sleepPhase !== 'start') return;
          petState.sleepPhase = 'loop';
          syncDutyIndicators();
          player.play('sleep_loop', { loop: true });
          clearSleepTimers();
          petState.sleepZzzTimer = setInterval(() => {
            if (petState.sleepPhase === 'loop' && !document.hidden) {
              spawnParticles('zzz', 2);
            }
          }, 4200);
          petState.sleepDreamTimer = setInterval(() => {
            if (petState.sleepPhase === 'loop' && !document.hidden) {
              say(pickOne(SLEEP_DREAM_LINES), 3600, 'sleep');
            }
          }, 32000);
        },
      });
    };

    if (petState.mode !== 'seated') {
      returnToStool({ silent: true, onArrived: startNow });
    } else {
      startNow();
    }
  }

  function wakeUp({ immediate = false, silent = false, afterWake = null } = {}) {
    if (!petState.sleepPhase) {
      afterWake?.();
      return;
    }
    const prevPhase = petState.sleepPhase;
    clearSleepTimers();
    petState.sleepRefuseCount = 0;

    if (immediate || prevPhase === 'start') {
      petState.sleepPhase = null;
      syncDutyIndicators();
      player.play('idle_breathe', { loop: true });
      afterWake?.();
      return;
    }

    petState.sleepPhase = 'end';
    syncDutyIndicators();
    if (!silent) {
      say(maybeKaomoji(pickOne(SLEEP_END_LINES), 0.6), 3000);
      spawnParticles('sparkle', 5);
    }
    player.play('sleep_end', {
      loop: false,
      onEnded: () => {
        if (petState.sleepPhase === 'end') {
          petState.sleepPhase = null;
          syncDutyIndicators();
        }
        if (afterWake) afterWake();
        else playIdleLoop();
      },
    });
  }

  function playIdleLoop() {
    if (petState.sleepPhase) return;
    setPoseClass('');
    setSprite('front');
    player.play('idle_breathe', { loop: true });
  }

  /* ==================== 双池配额档位钱袋联动 ==================== */
  function syncQuota(quota, meta = {}) {
    petState.quotaInfo = { quota, ...meta };
  }

  function buildQuotaSummary() {
    const info = petState.quotaInfo;
    const quota = info?.quota;
    if (!quota) {
      return { clip: 'quota_mid', text: '配额还在深海同步中，稍等一会儿再帮你瞧瞧~', mood: 'quota', pct: 50 };
    }
    const pools = Array.isArray(quota.pools) && quota.pools.length ? quota.pools : [{ ...quota, key: info.liveKey || 'gemini' }];
    const min5h = Number(info.min5h ?? 10);
    const minWk = Number(info.minWk ?? 15);
    const lines = [];
    let activeMinPct = 100;

    pools.forEach((p) => {
      const name = p.key === 'claude' ? 'Claude&GPT' : 'Gemini';
      const f = typeof p.five_hour_remaining_pct === 'number' ? Math.round(p.five_hour_remaining_pct) : null;
      const w = typeof p.weekly_remaining_pct === 'number' ? Math.round(p.weekly_remaining_pct) : null;
      if (f !== null || w !== null) {
        lines.push(`${name}: 5h ${f ?? '—'}% · 周 ${w ?? '—'}%`);
      }
      if (p.key === (info.liveKey || quota.active_pool || 'gemini')) {
        const candidates = [f, w].filter((v) => typeof v === 'number');
        if (candidates.length) activeMinPct = Math.min(...candidates);
      }
    });

    let clip = 'quota_full';
    let prefix = '钱袋鼓鼓的！当前双池额度超充裕~';
    if (activeMinPct <= Math.max(min5h, minWk)) {
      clip = 'quota_empty';
      prefix = '呜哇钱袋快见底啦，快要切去备用池啦！';
    } else if (activeMinPct < 35) {
      clip = 'quota_low';
      prefix = '数了数额度有点紧张，注意省着点烧哦~';
    } else if (activeMinPct < 70) {
      clip = 'quota_mid';
      prefix = '额度余量稳稳当当，继续安心聊天吧~';
    }

    const detail = lines.length ? `\n${lines.join('\n')}` : '';
    return { clip, text: `${prefix}${detail}`, mood: 'quota', pct: activeMinPct };
  }

  function showQuotaPerformance({ targetEl = null } = {}) {
    petState.lastQuotaReportAt = Date.now();
    const report = buildQuotaSummary();
    const perform = () => {
      triggerSquash(0.15);
      spawnParticles(report.pct < 35 ? 'alert' : 'coin', 6);
      say(report.text, 4800, report.mood);
      player.play(report.clip, {
        loop: false,
        onEnded: () => {
          if (petState.mode === 'reacting') {
            scheduleReturnToStool(1600);
          } else {
            playIdleLoop();
          }
        },
      });
    };

    if (petState.sleepPhase) {
      wakeUp({ immediate: true, silent: true });
    }
    if (targetEl && petState.enabled) {
      const spot = findSafeSpotNear(targetEl);
      walkTo(spot.x, spot.y, {
        clamp: true,
        moveStyle: MOVE_STYLES[0],
        onArrive: () => {
          petState.mode = 'reacting';
          syncDutyIndicators();
          perform();
        },
      });
    } else {
      perform();
    }
  }

  /* ==================== 行走、离座、归座与即兴表演 ==================== */
  function stopMotionLoops() {
    petState.walkToken += 1;
    petState.hopping = false;
    const body = $('pet-body');
    if (body) {
      body.style.setProperty('--pet-sq-x', '1');
      body.style.setProperty('--pet-sq-y', '1');
    }
    if (petState.walkRaf !== null) {
      cancelAnimationFrame(petState.walkRaf);
      petState.walkRaf = null;
    }
    if (petState.throwRaf !== null) {
      cancelAnimationFrame(petState.throwRaf);
      petState.throwRaf = null;
    }
    if (petState.dragRaf !== null) {
      cancelAnimationFrame(petState.dragRaf);
      petState.dragRaf = null;
    }
    clearTimeout(petState.returnTimer);
    petState.returnTimer = null;
  }

  function leaveStoolIfNeeded() {
    if (petState.mode !== 'seated') return;
    const activeKey = getActiveStoolKey();
    const origin = getStoolSeatPoint(activeKey);
    petState.x = origin.x;
    petState.y = origin.y;
    petState.hopping = false;
    petState.mode = 'walking';
    syncStoolVisuals();
    triggerStoolBounce(activeKey);
    renderActorTransform();
  }

  function walkSegment(targetX, targetY, token, { clamp = true, onArrive = null, endPose = 'front', moveStyle = null } = {}) {
    if (petState.walkToken !== token) return;
    const target = clamp ? clampPosition(targetX, targetY) : { x: targetX, y: targetY };
    const startX = petState.x;
    const startY = petState.y;
    const dx = target.x - startX;
    const dy = target.y - startY;
    const dist = Math.hypot(dx, dy);

    if (dist < 18 || prefersReducedMotion()) {
      petState.x = target.x;
      petState.y = target.y;
      if (Math.abs(dx) > 4) petState.facing = dx < 0 ? 1 : -1;
      setSprite(endPose);
      setPoseClass('');
      renderActorTransform();
      onArrive?.();
      return;
    }

    const style = moveStyle || pickOne(MOVE_STYLES);
    const speed = style.speed || WALK_SPEED_PX;
    const duration = Math.max(WALK_MIN_MS, Math.min(WALK_MAX_MS, (dist / speed) * 1000));
    const t0 = performance.now();
    let lastStepFx = t0;

    if (Math.abs(dx) > 4) {
      petState.facing = dx < 0 ? 1 : -1;
    }
    setSprite('side');
    setPoseClass('is-walking');
    player.play(style.clip, { loop: true });

    const step = (now) => {
      if (petState.walkToken !== token) return;
      const p = Math.min(1, (now - t0) / duration);
      const ease = p < 0.5 ? 4 * p * p * p : 1 - Math.pow(-2 * p + 2, 3) / 2;
      petState.x = startX + dx * ease;
      petState.y = startY + dy * ease;
      renderActorTransform();

      if (now - lastStepFx > 320 && p < 0.88) {
        lastStepFx = now;
        spawnParticles('splash', 1);
      }

      if (p < 1) {
        petState.walkRaf = requestAnimationFrame(step);
      } else {
        petState.walkRaf = null;
        setPoseClass('');
        setSprite(endPose);
        triggerSquash(0.13);
        onArrive?.();
      }
    };
    petState.walkRaf = requestAnimationFrame(step);
  }

  // 离岛和归岛共用一条抛物线，落点按当前舞台计算。
  function hopIsland(activeKey, token, destination, onDone) {
    const home = getStoolSeatPoint(activeKey);
    const returning = !destination;
    const start = returning ? {x: petState.x, y: petState.y} : home;
    const end = destination || home;
    const dir = end.x >= start.x ? 1 : -1;
    const height = Math.min(78, Math.max(18, Math.min(start.y, end.y) - 145));
    const duration = returning ? 640 : 560;
    const startTime = performance.now();
    petState.seatHost = activeKey;
    petState.mode = 'walking';
    petState.hopping = !returning;
    petState.facing = -dir;
    setActorSizeClass(returning ? 'roam' : activeKey);
    syncStoolVisuals();
    setSprite('side');
    setPoseClass('pose-hop');
    const clip = returning ? OPTIONAL_CUSTOM_CLIPS.jump_in : OPTIONAL_CUSTOM_CLIPS.climb_out;
    player.play(clip || 'click_jump', {loop: false, forceRestart: true});
    if (!returning) {
      triggerStoolBounce(activeKey);
      spawnParticles('splash', 4);
    }
    const tick = now => {
      if (token !== petState.walkToken) return;
      const u = Math.max(0, Math.min(1, (now - startTime) / duration));
      petState.x = start.x + (end.x - start.x) * u;
      petState.y = start.y + (end.y - start.y) * u - 4 * height * u * (1 - u);
      setTiltDeg(dir * 10 * Math.sin(u * Math.PI * 2));
      renderActorTransform();
      if (u < 1) {
        petState.walkRaf = requestAnimationFrame(tick);
        return;
      }
      petState.walkRaf = null;
      petState.hopping = false;
      setTiltDeg(0);
      setPoseClass('');
      if (returning) {
        petState.mode = 'seated';
        petState.facing = 1;
        setSprite('front');
        triggerStoolBounce(activeKey);
        playCuteSound('splash');
      }
      syncStoolVisuals();
      triggerSquash(0.16);
      spawnParticles('splash', 5);
      onDone?.();
    };
    petState.walkRaf = requestAnimationFrame(tick);
  }

  function walkTo(targetX, targetY, { clamp = true, onArrive = null, endPose = 'front', moveStyle = null } = {}) {
    const wasSeated = petState.mode === 'seated';
    stopMotionLoops();
    if (petState.sleepPhase) wakeUp({ immediate: true, silent: true });
    restTiltSmooth();

    const token = ++petState.walkToken;
    const activeKey = getActiveStoolKey();
    const target = clamp ? clampPosition(targetX, targetY) : { x: targetX, y: targetY };

    if (wasSeated) {
      if (prefersReducedMotion()) {
        const origin = getStoolSeatPoint(activeKey);
        petState.x = origin.x;
        petState.y = origin.y;
        petState.mode = 'walking';
        syncStoolVisuals();
        walkSegment(target.x, target.y, token, { clamp: false, onArrive, endPose, moveStyle });
      } else {
        const island = getIslandGeometry(activeKey);
        const exit = island.exitPoint(target.x >= island.seatX ? 1 : -1);
        hopIsland(activeKey, token, exit, () => {
          walkSegment(target.x, target.y, token, { clamp: false, onArrive, endPose, moveStyle });
        });
      }
      return;
    }

    petState.mode = 'walking';
    syncDutyIndicators();
    walkSegment(target.x, target.y, token, { clamp: false, onArrive, endPose, moveStyle });
  }

  function returnToStool({ immediate = false, silent = false, onArrived = null } = {}) {
    stopMotionLoops();
    petState.busyReaction = false;
    restTiltSmooth();
    const activeKey = getActiveStoolKey();
    const geom = getIslandGeometry(activeKey);

    if (petState.mode === 'seated') {
      syncStoolVisuals();
      if (!petState.sleepPhase) playIdleLoop();
      onArrived?.();
      return;
    }

    if (immediate || prefersReducedMotion()) {
      petState.mode = 'seated';
      petState.facing = 1;
      setPoseClass('');
      setSprite('front');
      hideBubble();
      syncStoolVisuals();
      triggerStoolBounce(activeKey);
      if (!petState.sleepPhase) playIdleLoop();
      onArrived?.();
      return;
    }

    const token = ++petState.walkToken;
    petState.mode = 'walking';
    syncDutyIndicators();
    if (!silent) {
      say('跳回小岛晒太阳啦~', 1800);
    }

    const entry = geom.exitPoint(petState.x >= geom.seatX ? 1 : -1);
    const finishReturn = () => {
      if (onArrived) onArrived();
      else playIdleLoop();
    };

    if (Math.hypot(entry.x - petState.x, entry.y - petState.y) > 28) {
      walkSegment(entry.x, entry.y, token, {
        clamp: false,
        endPose: 'side',
        moveStyle: MOVE_STYLES[0],
        onArrive: () => hopIsland(activeKey, token, null, finishReturn),
      });
    } else {
      hopIsland(activeKey, token, null, finishReturn);
    }
  }

  function scheduleReturnToStool(delayMs = 3200) {
    clearTimeout(petState.returnTimer);
    petState.returnTimer = setTimeout(() => {
      if (petState.mode !== 'dragging' && petState.mode !== 'thrown') {
        returnToStool();
      }
    }, delayMs);
  }

  function performAct(clipKey = null, { sayLine = true } = {}) {
    petState.lastInteractionAt = Date.now();
    if (petState.sleepPhase) {
      wakeUp({ silent: false, afterWake: () => performAct(clipKey, { sayLine }) });
      return;
    }
    const spec = clipKey
      ? PERFORM_ACTS.find((a) => a.clip === clipKey) || { clip: clipKey, fx: 'sparkle', lines: ['看本鱼现场表演一个绝活~'] }
      : pickOne(PERFORM_ACTS, PERFORM_ACTS.find((a) => a.clip === petState.lastPerformClip) || null);
    if (!spec) return;
    petState.lastPerformClip = spec.clip;
    triggerSquash(0.13);
    spawnParticles(spec.fx || 'sparkle', 4);
    if (sayLine) {
      say(maybeKaomoji(pickOne(spec.lines), 0.55), 3400);
    }
    player.play(spec.clip, {
      loop: false,
      forceRestart: true,
      onEnded: () => {
        if (petState.mode === 'seated' && !petState.sleepPhase) {
          playIdleLoop();
        } else if (petState.mode === 'reacting' && !petState.busyReaction) {
          playIdleLoop();
        }
      },
    });
  }

  /* ==================== 自主生命力调度（原地表演 + 东张西望 + 自主漫步 + 自动睡眠） ==================== */
  function isUserEditingOrModalOpen() {
    if (document.hidden) return true;
    if ($('backdrop')?.classList.contains('open')) return true;
    if (petState.menuOpen) return true;
    const ae = document.activeElement;
    if (ae && (ae.tagName === 'TEXTAREA' || ae.tagName === 'INPUT' || ae.tagName === 'SELECT')) {
      return true;
    }
    return false;
  }

  function roamOnce({ text = '', stayMs = 4200, style = null } = {}) {
    petState.lastInteractionAt = Date.now();
    if (petState.sleepPhase) {
      wakeUp({ silent: false, afterWake: () => roamOnce({ text, stayMs, style }) });
      return;
    }
    const bounds = getPlayBounds();
    const { minX, maxX, minY, maxY } = bounds;
    const rx = minX + Math.random() * Math.max(20, maxX - minX);
    const ry = Math.max(minY, maxY - 190 + Math.random() * 165);

    const chosenStyle = style || pickOne(MOVE_STYLES);
    const line = text || maybeKaomoji(pickOne(ROAM_LINES), 0.5);
    say(line, stayMs + 500);

    walkTo(rx, Math.min(maxY, ry), {
      clamp: true,
      moveStyle: chosenStyle,
      endPose: Math.random() < 0.25 ? 'back' : 'front',
      onArrive: () => {
        petState.mode = 'reacting';
        setPoseClass('pose-hop');
        syncDutyIndicators();
        // 到达目的地后顺便演一段随机小动作，生动活泼！
        const act = pickOne(PERFORM_ACTS, PERFORM_ACTS.find((a) => a.clip === petState.lastPerformClip) || null);
        petState.lastPerformClip = act.clip;
        spawnParticles(act.fx || 'sparkle', 4);
        player.play(act.clip, {
          loop: false,
          onEnded: () => {
            if (petState.mode === 'reacting' && !petState.busyReaction) {
              returnToStool();
            }
          },
        });
        // 兜底归座计时，防止视频结束事件被意外跳过
        scheduleReturnToStool(Math.max(stayMs, 6800));
      },
    });
  }

  function scheduleNextAutonomy() {
    clearTimeout(petState.autonomyTimer);
    // 10 ~ 18 秒即有鲜活生命力反应，不再干巴巴呆坐！
    const waitMs = 10000 + Math.random() * 8000;
    petState.autonomyTimer = setTimeout(() => {
      if (
        petState.mode === 'seated' &&
        !petState.busyReaction &&
        !petState.sleepPhase &&
        !prefersReducedMotion() &&
        !isUserEditingOrModalOpen()
      ) {
        // 超过 3 分钟无用户交互，自动进入三段式睡眠打盹
        if (Date.now() - petState.lastInteractionAt > AUTO_SLEEP_IDLE_MS && petState.useVideo) {
          enterSleep();
          scheduleNextAutonomy();
          return;
        }

        const roll = Math.random();
        if (petState.enabled && roll < 0.26) {
          // 26% 自主跳下小板凳巡逻漫步
          roamOnce();
        } else if (roll < 0.36 && petState.quotaInfo?.quota && Date.now() - petState.lastQuotaReportAt > 120000) {
          // 10% 播报一次双池配额钱袋状态
          showQuotaPerformance();
        } else if (roll < 0.48 && petState.useVideo) {
          // 12% 东张西望并翻个朝向
          player.play('turn_look', {
            loop: false,
            onEnded: () => {
              if (petState.mode === 'seated' && !petState.sleepPhase) {
                petState.facing = petState.facing === 1 ? -1 : 1;
                renderActorTransform();
                playIdleLoop();
              }
            },
          });
        } else {
          // 52% 在小板凳上表演吃 Token / 玩魔方 / 吐泡泡 / 女仆舞 / 写代码 / 拍鲸尾 / 屈膝礼 / 伸懒腰！
          performAct(null, { sayLine: Math.random() < 0.72 });
        }
      }
      scheduleNextAutonomy();
    }, waitMs);
  }

  /* ==================== 拖拽弹簧跟随 + 速度倾斜抛掷 + 撞墙眩晕 ==================== */
  function startThrowPhysics(vx, vy) {
    stopMotionLoops();
    petState.mode = 'thrown';
    petState.vx = Math.max(-1450, Math.min(1450, vx));
    petState.vy = Math.max(-1450, Math.min(1450, vy));
    setSprite('front');
    setPoseClass('pose-startle');
    syncDutyIndicators();

    let lastTs = performance.now();
    let impactAnimActive = false;

    const tick = (now) => {
      if (petState.mode !== 'thrown') return;
      const dt = Math.min(0.032, Math.max(0.004, (now - lastTs) / 1000));
      lastTs = now;

      petState.vy += 1260 * dt;
      petState.x += petState.vx * dt;
      petState.y += petState.vy * dt;

      const b = getPlayBounds();
      let bounced = false;
      let impactSpeed = 0;

      if (petState.x < b.minX) {
        petState.x = b.minX;
        impactSpeed = Math.max(impactSpeed, Math.abs(petState.vx));
        petState.vx = Math.abs(petState.vx) * 0.68;
        petState.facing = -1;
        bounced = true;
      } else if (petState.x > b.maxX) {
        petState.x = b.maxX;
        impactSpeed = Math.max(impactSpeed, Math.abs(petState.vx));
        petState.vx = -Math.abs(petState.vx) * 0.68;
        petState.facing = 1;
        bounced = true;
      }
      if (petState.y < b.minY) {
        petState.y = b.minY;
        impactSpeed = Math.max(impactSpeed, Math.abs(petState.vy));
        petState.vy = Math.abs(petState.vy) * 0.62;
        bounced = true;
      } else if (petState.y > b.maxY) {
        petState.y = b.maxY;
        impactSpeed = Math.max(impactSpeed, Math.abs(petState.vy));
        petState.vy = -Math.abs(petState.vy) * 0.5;
        petState.vx *= 0.82;
        bounced = true;
      }

      if (bounced) {
        triggerSquash(0.22);
        spawnParticles('splash', 3);
        playCuteSound('bonk');
        if (impactSpeed > 280 && !impactAnimActive) {
          impactAnimActive = true;
          say('哎呦撞到海屿边框了，晕乎乎的~', 2400);
          player.play('impact_dizzy', {
            loop: false,
            onEnded: () => {
              impactAnimActive = false;
              if (petState.mode === 'reacting') playIdleLoop();
            },
          });
        }
      }

      petState.vx *= Math.pow(0.32, dt);
      petState.vy *= Math.pow(0.72, dt);
      // 飞行速度倾斜（参考 dsh-pet flightTilt）
      const tilt = Math.max(-24, Math.min(24, petState.vx * 0.028));
      setTiltDeg(tilt);
      renderActorTransform();

      if (Math.hypot(petState.vx, petState.vy) < 46 && petState.y >= b.maxY - 6) {
        petState.throwRaf = null;
        petState.mode = 'reacting';
        setPoseClass('');
        restTiltSmooth();
        triggerSquash(0.18);
        spawnParticles('sparkle', 4);
        if (!impactAnimActive) {
          say('稳稳站住了！差点滚进海里~', 2400);
          playIdleLoop();
        }
        syncDutyIndicators();
        scheduleReturnToStool(3600);
        return;
      }
      petState.throwRaf = requestAnimationFrame(tick);
    };
    petState.throwRaf = requestAnimationFrame(tick);
  }

  /* ==================== 连戳情绪升级链交互（参考 dsh-desktop-pet） ==================== */
  function handlePetTap() {
    petState.lastInteractionAt = Date.now();
    closePetMenu();

    // 睡着时先撒娇拒醒 1 次，再戳第 2 下才揉眼醒来
    if (petState.sleepPhase === 'loop') {
      petState.sleepRefuseCount += 1;
      playCuteSound('tap');
      triggerSquash(0.12);
      if (petState.sleepRefuseCount < 2) {
        say(pickOne(SLEEP_REFUSE_LINES), 2600, 'sleep');
        spawnParticles('zzz', 2);
      } else {
        wakeUp({ silent: false });
      }
      return;
    }
    if (petState.sleepPhase === 'start') {
      wakeUp({ immediate: true, silent: true });
    }

    const now = Date.now();
    petState.tapStreak = now - petState.lastTapAt < 10000 ? petState.tapStreak + 1 : 1;
    petState.lastTapAt = now;
    playCuteSound('tap');
    triggerSquash(0.19);
    syncDutyIndicators();

    let reaction;
    let mood = '';
    if (petState.tapStreak >= 6) {
      reaction = pickOne(POKE_TIER3);
      mood = 'angry';
    } else if (petState.tapStreak >= 3) {
      reaction = pickOne(POKE_TIER2);
      if (petState.tapStreak === 4 && petState.mode === 'seated' && petState.enabled) {
        roamOnce({ text: '好啦好啦别戳了，下来陪你走两步！', stayMs: 4200 });
        return;
      }
    } else {
      reaction = pickOne(POKE_TIER1);
    }

    spawnParticles(reaction.fx, petState.tapStreak >= 6 ? 5 : 4);
    setPoseClass(petState.tapStreak >= 6 ? 'pose-startle' : 'pose-hop');
    say(mood === 'angry' ? reaction.text : maybeKaomoji(reaction.text, 0.55), 2800, mood);

    player.play(reaction.clip, {
      loop: false,
      forceRestart: true,
      onEnded: () => {
        if (petState.mode === 'seated' && !petState.sleepPhase) {
          playIdleLoop();
        } else if (petState.mode === 'reacting' && !petState.busyReaction) {
          playIdleLoop();
        }
      },
    });

    if (petState.mode !== 'seated' && !petState.busyReaction) {
      scheduleReturnToStool(4200);
    }
  }

  function handleStoolTap(which) {
    petState.lastInteractionAt = Date.now();
    if (petState.mode !== 'seated') {
      playCuteSound('pop');
      returnToStool();
      return;
    }
    if (!petState.videoReady) {
      handlePetTap();
      const origin = getStoolSeatPoint(which);
      petState.x = origin.x;
      petState.y = origin.y;
      renderActorTransform();
    } else {
      handlePetTap();
    }
  }

  /* ==================== 右键 / 快捷手账互动菜单 ==================== */
  function openPetMenu(clientX, clientY) {
    const menu = $('pet-menu');
    if (!menu) return;
    syncDutyIndicators();
    const mw = 236;
    const mh = 290;
    const x = Math.max(12, Math.min(window.innerWidth - mw - 12, clientX));
    const y = Math.max(12, Math.min(window.innerHeight - mh - 12, clientY));
    menu.style.left = `${Math.round(x)}px`;
    menu.style.top = `${Math.round(y)}px`;
    menu.classList.add('open');
    menu.setAttribute('aria-hidden', 'false');
    petState.menuOpen = true;
    playCuteSound('pop');
  }

  function closePetMenu() {
    const menu = $('pet-menu');
    if (!menu || !petState.menuOpen) return;
    menu.classList.remove('open');
    menu.setAttribute('aria-hidden', 'true');
    petState.menuOpen = false;
  }

  function setupPointerInteractions() {
    const startDragSession = (e, fromStoolWhich = null) => {
      if (e.button !== undefined && e.button !== 0) return;
      petState.lastInteractionAt = Date.now();
      closePetMenu();

      if (fromStoolWhich && petState.mode !== 'seated') {
        handleStoolTap(fromStoolWhich);
        return;
      }

      const startPt = { x: e.clientX, y: e.clientY };
      const origin = fromStoolWhich ? getStoolSeatPoint(fromStoolWhich) : { x: petState.x, y: petState.y };
      const dragSession = {
        pointerId: e.pointerId,
        fromStoolWhich,
        startX: startPt.x,
        startY: startPt.y,
        offsetX: origin.x - startPt.x,
        offsetY: origin.y - startPt.y,
        targetX: origin.x,
        targetY: origin.y,
        svx: 0,
        svy: 0,
        moved: false,
        samples: [{ x: startPt.x, y: startPt.y, t: performance.now() }],
      };
      petState.dragInfo = dragSession;

      const startSpringLoop = () => {
        let last = performance.now();
        const step = (now) => {
          if (!petState.dragInfo || petState.mode !== 'dragging') {
            petState.dragRaf = null;
            return;
          }
          const dt = Math.min(0.032, Math.max(0.004, (now - last) / 1000));
          last = now;
          // 过阻尼弹簧跟手（参考 dsh-pet/motion/drag-follow.ts）
          const k = 280;
          const c = 30;
          const ax = (dragSession.targetX - petState.x) * k - dragSession.svx * c;
          const ay = (dragSession.targetY - petState.y) * k - dragSession.svy * c;
          dragSession.svx += ax * dt;
          dragSession.svy += ay * dt;
          petState.x += dragSession.svx * dt;
          petState.y += dragSession.svy * dt;
          setTiltDeg(Math.max(-18, Math.min(18, -dragSession.svx * 0.015)));
          renderActorTransform();
          petState.dragRaf = requestAnimationFrame(step);
        };
        petState.dragRaf = requestAnimationFrame(step);
      };

      const onMove = (ev) => {
        if (!petState.dragInfo || ev.pointerId !== dragSession.pointerId) return;
        const dist = Math.hypot(ev.clientX - dragSession.startX, ev.clientY - dragSession.startY);
        if (!dragSession.moved && dist >= 7) {
          dragSession.moved = true;
          const wasSeated = petState.mode === 'seated';
          const activeKey = getActiveStoolKey();
          stopMotionLoops();
          if (petState.sleepPhase) wakeUp({ immediate: true, silent: true });
          leaveStoolIfNeeded();
          petState.mode = 'dragging';
          petState.busyReaction = false;
          if (wasSeated) {
            playCuteSound('splash');
            spawnParticles('splash', 6);
            triggerStoolBounce(activeKey);
          }
          $('pet-hit')?.classList.add('is-dragging');
          setSprite('front');
          setPoseClass('pose-dangle');
          player.play('drag_hang', { loop: true });
          say(wasSeated ? '哇呀！被主人从小岛上一把拎起来啦~' : '哇呀！被主人拎起来悬空蹬腿啦~', 0);
          syncDutyIndicators();
          startSpringLoop();
        }
        if (dragSession.moved) {
          const next = clampPosition(ev.clientX + dragSession.offsetX, ev.clientY + dragSession.offsetY);
          dragSession.targetX = next.x;
          dragSession.targetY = next.y;
          const now = performance.now();
          dragSession.samples.push({ x: ev.clientX, y: ev.clientY, t: now });
          while (dragSession.samples.length > 8 && now - dragSession.samples[0].t > 120) {
            dragSession.samples.shift();
          }
        }
      };

      const onEnd = (ev) => {
        if (!petState.dragInfo || ev.pointerId !== dragSession.pointerId) return;
        window.removeEventListener('pointermove', onMove);
        window.removeEventListener('pointerup', onEnd);
        window.removeEventListener('pointercancel', onEnd);
        if (petState.dragRaf !== null) {
          cancelAnimationFrame(petState.dragRaf);
          petState.dragRaf = null;
        }
        $('pet-hit')?.classList.remove('is-dragging');
        petState.dragInfo = null;

        if (!dragSession.moved) {
          if (fromStoolWhich) handleStoolTap(fromStoolWhich);
          else handlePetTap();
          return;
        }

        const samples = dragSession.samples;
        const tail = samples[samples.length - 1];
        const head = samples.find((s) => tail.t - s.t <= 110) || samples[0];
        const dt = Math.max(0.016, (tail.t - head.t) / 1000);
        const vx = (tail.x - head.x) / dt;
        const vy = (tail.y - head.y) / dt;

        if (Math.hypot(vx, vy) > 250 && !prefersReducedMotion()) {
          startThrowPhysics(vx * 0.85, vy * 0.85);
        } else {
          petState.mode = 'reacting';
          setPoseClass('');
          restTiltSmooth();
          triggerSquash(0.16);
          playIdleLoop();
          say('稳稳落回海屿地面啦~', 2200);
          syncDutyIndicators();
          scheduleReturnToStool(3200);
        }
      };

      window.addEventListener('pointermove', onMove);
      window.addEventListener('pointerup', onEnd);
      window.addEventListener('pointercancel', onEnd);
    };

    const heroAnchor = $('hero-stool-anchor');
    const cogAnchor = $('cognition-stool-anchor');
    const dockAnchor = $('dock-stool-anchor');
    const petHit = $('pet-hit');

    heroAnchor?.addEventListener('pointerdown', (e) => startDragSession(e, 'hero'));
    cogAnchor?.addEventListener('pointerdown', (e) => startDragSession(e, 'cognition'));
    dockAnchor?.addEventListener('pointerdown', (e) => startDragSession(e, 'dock'));
    petHit?.addEventListener('pointerdown', (e) => startDragSession(e, null));

    const onContextMenu = (e) => {
      e.preventDefault();
      openPetMenu(e.clientX, e.clientY);
    };
    heroAnchor?.addEventListener('contextmenu', onContextMenu);
    cogAnchor?.addEventListener('contextmenu', onContextMenu);
    dockAnchor?.addEventListener('contextmenu', onContextMenu);
    petHit?.addEventListener('contextmenu', onContextMenu);

    [heroAnchor, cogAnchor, dockAnchor].forEach((anchor) => {
      anchor?.addEventListener('keydown', (e) => {
        if (e.key === 'Enter' || e.key === ' ') {
          e.preventDefault();
          handleStoolTap(anchor.dataset.stool);
        }
      });
    });

    petHit?.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' || e.key === ' ') {
        e.preventDefault();
        handlePetTap();
      }
    });

    // 右键菜单交互绑定
    const menu = $('pet-menu');
    menu?.addEventListener('click', (e) => {
      const clipBtn = e.target.closest('[data-pet-clip]');
      if (clipBtn) {
        const clip = clipBtn.dataset.petClip;
        closePetMenu();
        performAct(clip, { sayLine: true });
      }
    });

    $('pet-menu-roam')?.addEventListener('click', () => {
      closePetMenu();
      if (petState.mode === 'seated') roamOnce();
      else returnToStool();
    });

    $('pet-menu-quota')?.addEventListener('click', () => {
      closePetMenu();
      showQuotaPerformance();
    });

    $('pet-menu-sleep')?.addEventListener('click', () => {
      closePetMenu();
      if (petState.sleepPhase) wakeUp({ silent: false });
      else enterSleep();
    });

    $('pet-menu-sound')?.addEventListener('click', () => {
      petState.soundEnabled = !petState.soundEnabled;
      try {
        localStorage.setItem(SOUND_STORAGE_KEY, petState.soundEnabled ? 'on' : 'off');
      } catch {}
      if (petState.soundEnabled) playCuteSound('pop');
      syncDutyIndicators();
    });

    document.addEventListener('pointerdown', (e) => {
      if (petState.menuOpen && !$('pet-menu')?.contains(e.target)) {
        closePetMenu();
      }
    });

    document.addEventListener('keydown', (e) => {
      if (e.key === 'Escape' && petState.menuOpen) {
        closePetMenu();
      }
    });
  }

  /* ==================== 全站控制台操作实时联动系统 ==================== */
  function findSafeSpotNear(targetEl) {
    const b = getPlayBounds();
    const drawer = $('sticker-drawer');
    if (drawer && drawer.classList.contains('open')) {
      const dr = drawer.getBoundingClientRect();
      return clampPosition(Math.max(b.minX, dr.left - 78), Math.min(b.maxY, dr.top + 260));
    }
    if (!targetEl || typeof targetEl.getBoundingClientRect !== 'function') {
      return clampPosition(window.innerWidth * 0.62, window.innerHeight - 64);
    }
    const r = targetEl.getBoundingClientRect();
    if (r.width <= 0 || r.height <= 0) {
      return clampPosition(window.innerWidth * 0.62, window.innerHeight - 64);
    }
    const rightCandidate = r.right + 68;
    const leftCandidate = r.left - 68;
    let tx;
    if (rightCandidate <= b.maxX) tx = rightCandidate;
    else if (leftCandidate >= b.minX) tx = leftCandidate;
    else tx = Math.min(b.maxX, Math.max(b.minX, r.left + r.width * 0.85));
    const ty = Math.min(b.maxY, Math.max(b.minY, r.bottom + 26));
    return clampPosition(tx, ty);
  }

  const EVENT_SPEC = {
    model_pick: { clip: 'work_pace', loop: false, pose: 'pose-peek', fx: 'sparkle', count: 4, text: '要换个新模型试试手感嘛？', stayMs: 5600, busy: false },
    model_switching: { clip: 'work_busy', loop: true, pose: 'pose-work', fx: 'splash', count: 3, text: '正在切换引擎并校验双池配额…', stayMs: 14000, busy: true },
    model_switched: { clip: 'work_celebrate', loop: false, pose: 'pose-celebrate', fx: 'sparkle', count: 7, text: '引擎热切换完成，新脑瓜就位啦！', stayMs: 3600, busy: false },
    routing_edit: { clip: 'work_pace', loop: false, pose: 'pose-peek', fx: 'note', count: 3, text: '容灾链路调整中，别忘了点保存哦~', stayMs: 6200, busy: false },
    routing_saved: { clip: 'work_celebrate', loop: false, pose: 'pose-celebrate', fx: 'sparkle', count: 6, text: '三级容灾链已经锁好，稳稳的！', stayMs: 3200, busy: false },
    quota_refresh: { clip: 'work_busy', loop: true, pose: 'pose-work', fx: 'splash', count: 4, text: '潜到深海里摸一下最新额度…', stayMs: 14000, busy: true },
    quota_done: { clip: 'quota_full', loop: false, pose: 'pose-celebrate', fx: 'coin', count: 6, text: '双池最新配额同步回来啦！', stayMs: 4200, busy: false },
    persona_editing: { clip: 'act_code', loop: true, pose: 'pose-work', fx: 'note', count: 2, text: '主人正在写人设手账，本鱼认真记笔记~', stayMs: 8500, busy: false },
    persona_saved: { clip: 'work_archive', loop: false, pose: 'pose-celebrate', fx: 'heart', count: 7, text: '新的人设灵魂注入成功啦~', stayMs: 3600, busy: false },
    persona_discard: { clip: 'act_stretch', loop: false, pose: 'pose-hop', fx: 'splash', count: 3, text: '还原回刚刚的稳妥人设啦~', stayMs: 2800, busy: false },
    persona_rollback: { clip: 'work_celebrate', loop: false, pose: 'pose-celebrate', fx: 'sparkle', count: 5, text: '时光倒流，人设已经回滚好咯！', stayMs: 3200, busy: false },
    sticker_drawer: { clip: 'work_pace', loop: true, pose: 'pose-peek', fx: 'heart', count: 4, text: '挑表情包中！有新图的话我超期待~', stayMs: 16000, busy: true },
    sticker_saved: { clip: 'work_celebrate', loop: false, pose: 'pose-celebrate', fx: 'heart', count: 7, text: '表情包库又丰富啦，本鱼记住它了！', stayMs: 3400, busy: false },
    sticker_toggled: { clip: 'work_archive', loop: false, pose: 'pose-hop', fx: 'sparkle', count: 4, text: '已记好这张表情包的启停状态~', stayMs: 2800, busy: false },
    sticker_deleted: { clip: 'work_archive', loop: false, pose: 'pose-hop', fx: 'splash', count: 4, text: '这张旧图已经打包收好移出库啦~', stayMs: 2800, busy: false },
    memory_saved: { clip: 'work_archive', loop: false, pose: 'pose-celebrate', fx: 'note', count: 6, text: '重要记忆写进手账，肯定牢牢记住！', stayMs: 3400, busy: false },
    memory_deleted: { clip: 'work_archive', loop: false, pose: 'pose-hop', fx: 'splash', count: 4, text: '旧记忆/对话已经妥善归档清理啦~', stayMs: 2800, busy: false },
    guardrail_edit: { clip: 'work_pace', loop: false, pose: 'pose-peek', fx: 'note', count: 3, text: '在调整护栏与时空参数嘛？记得保存哦~', stayMs: 7000, busy: false },
    guardrail_saved: { clip: 'work_celebrate', loop: false, pose: 'pose-celebrate', fx: 'sparkle', count: 6, text: '新护栏与双地时空配置立即生效啦！', stayMs: 3200, busy: false },
    sandbox_thinking: { clip: 'work_think', loop: true, pose: 'pose-work', fx: 'note', count: 4, text: '收到消息啦，正在认真冒泡想回复…', stayMs: 20000, busy: true },
    sandbox_replied: { clip: 'work_celebrate', loop: false, pose: 'pose-celebrate', fx: 'heart', count: 7, text: '试聊回复送达！看看我回答得怎么样？', stayMs: 3600, busy: false },
    cognition_saved: { clip: 'work_celebrate', loop: false, pose: 'pose-celebrate', fx: 'heart', count: 7, text: '主人档案和性格调教都记进心里啦，天气也同步好咯~', stayMs: 3600, busy: false },
    impression_refreshing: { clip: 'work_think', loop: true, pose: 'pose-work', fx: 'note', count: 4, text: '正在翻小手账整理对你的印象，马上写好…', stayMs: 20000, busy: true },
    impression_refreshed: { clip: 'act_curtsy', loop: false, pose: 'pose-celebrate', fx: 'sparkle', count: 8, text: '全新手账印象写好啦，快看看本鱼眼里可爱的你~', stayMs: 4200, busy: false },
    life_feed_rice: { clip: 'act_token', loop: false, pose: 'pose-celebrate', fx: 'heart', count: 8, text: '热腾腾的大白饭！啊呜啊呜太香啦，幸福到冒泡~', stayMs: 4200, busy: false },
    life_feed_snack: { clip: 'act_dance', loop: false, pose: 'pose-celebrate', fx: 'sparkle', count: 8, text: '脆脆的小零食和小鱼干！开心转圈圈~', stayMs: 4000, busy: false },
    life_praise: { clip: 'click_jump', loop: false, pose: 'pose-celebrate', fx: 'heart', count: 9, text: '嘿嘿被主人摸头夸夸啦，小尾巴摇成螺旋桨~', stayMs: 4000, busy: false },
    life_reroll: { clip: 'act_bubble', loop: false, pose: 'pose-celebrate', fx: 'sparkle', count: 6, text: '今天的新日程写好啦，待会聊给你听~', stayMs: 3600, busy: false },
    error: { clip: 'work_sigh', loop: false, pose: 'pose-startle', fx: 'alert', count: 4, text: '呜哇好像碰上点小插曲，快瞧瞧提示~', stayMs: 3600, busy: false },
  };

  function react(eventName, payload = {}) {
    petState.lastInteractionAt = Date.now();
    if (petState.mode === 'dragging') return;
    if ($('confirm-modal')?.classList.contains('open')) return;

    const spec = EVENT_SPEC[eventName];
    if (!spec) return;

    // 如果是配额同步完成，动态匹配对应档位钱袋动画与播报文案
    if (eventName === 'quota_done') {
      showQuotaPerformance({ targetEl: petState.enabled ? payload.targetEl : null });
      return;
    }

    if (petState.sleepPhase) {
      wakeUp({ immediate: true, silent: true });
    }

    const customText = payload.text || spec.text;
    petState.busyReaction = Boolean(spec.busy);

    // 关闭自主漫步时，仍留在小板凳上实时表演对应工作动画，绝不“僵死”！
    if (!petState.enabled || prefersReducedMotion()) {
      triggerSquash(0.13);
      spawnParticles(spec.fx, spec.count);
      say(customText, Math.min(3600, spec.stayMs));
      player.play(spec.clip, {
        loop: spec.loop,
        forceRestart: true,
        onEnded: () => {
          if (!spec.loop) playIdleLoop();
        },
      });
      return;
    }

    const spot = findSafeSpotNear(payload.targetEl);
    const arrive = () => {
      petState.mode = 'reacting';
      setSprite('front');
      setPoseClass(spec.pose);
      triggerSquash(spec.pose === 'pose-celebrate' ? 0.19 : 0.13);
      spawnParticles(spec.fx, spec.count);
      say(customText, spec.busy ? 10000 : spec.stayMs);
      syncDutyIndicators();
      player.play(spec.clip, {
        loop: spec.loop,
        forceRestart: true,
        onEnded: () => {
          if (!spec.loop && petState.mode === 'reacting' && !petState.busyReaction) {
            scheduleReturnToStool(1200);
          }
        },
      });
      scheduleReturnToStool(spec.stayMs);
    };

    const dist = Math.hypot(spot.x - petState.x, spot.y - petState.y);
    if (petState.mode !== 'seated' && dist < 52) {
      arrive();
    } else {
      say(customText, spec.busy ? 10000 : spec.stayMs);
      walkTo(spot.x, spot.y, { clamp: true, moveStyle: MOVE_STYLES[0], endPose: 'front', onArrive: arrive });
    }
  }

  /* ==================== 开关、切页、视口同步与初始化 ==================== */
  function setEnabled(nextEnabled, { silent = false } = {}) {
    petState.enabled = Boolean(nextEnabled);
    petState.lastInteractionAt = Date.now();
    try {
      localStorage.setItem(STORAGE_KEY, petState.enabled ? 'on' : 'off');
    } catch {}

    if (!petState.enabled) {
      returnToStool({ immediate: false, silent: true });
      if (!silent) say('好呀，本鱼乖乖在小岛上不乱跑啦~', 2600);
    } else {
      syncStoolVisuals();
      if (!silent) {
        roamOnce({ text: '充电完毕，大肥鱼又活蹦乱跳上线啦！', stayMs: 3600 });
      }
    }
    syncDutyIndicators();
  }

  function onTabChange(tabName) {
    if (tabName !== petState.activeTab) hideBubble();
    petState.activeTab = tabName || 'overview';
    closePetMenu();
    if (petState.mode === 'seated') {
      syncStoolVisuals();
      if (petState.activeTab === 'overview' || petState.activeTab === 'cognition') {
        setTimeout(() => {
          if (petState.mode === 'seated') syncStoolVisuals();
        }, 240);
      }
    } else if (petState.mode === 'reacting' && !petState.busyReaction) {
      returnToStool({ immediate: true, silent: true });
    } else {
      syncStoolVisuals();
    }
  }

  function onBackdropChange() {
    closePetMenu();
    syncStoolVisuals();
  }

  function init() {
    try {
      petState.enabled = localStorage.getItem(STORAGE_KEY) !== 'off';
      petState.soundEnabled = localStorage.getItem(SOUND_STORAGE_KEY) !== 'off';
    } catch {
      petState.enabled = true;
      petState.soundEnabled = true;
    }

    petState.useVideo = supportsWebmAlpha();
    if (!petState.useVideo) {
      $('pet-actor')?.classList.add('fallback-mode');
      [SPRITES.side, SPRITES.back].forEach((url) => {
        const img = new Image();
        img.src = url;
      });
    }

    $('btn-pet-toggle')?.addEventListener('click', () => {
      setEnabled(!petState.enabled);
    });

    $('btn-duty-pet-walk')?.addEventListener('click', () => {
      if (!petState.enabled) {
        setEnabled(true);
        return;
      }
      if (petState.mode === 'seated') {
        roamOnce({ text: '收到主人点名，下来溜达一圈巡逻啦~', stayMs: 4200 });
      } else {
        returnToStool();
      }
    });

    $('btn-duty-pet-act')?.addEventListener('click', () => {
      performAct(null, { sayLine: true });
    });

    $('btn-duty-pet-sleep')?.addEventListener('click', () => {
      if (petState.sleepPhase) wakeUp({ silent: false });
      else enterSleep();
    });

    const scheduleViewportSync = () => {
      if (petState.scrollRaf !== null) return;
      petState.scrollRaf = requestAnimationFrame(() => {
        petState.scrollRaf = null;
        if (petState.mode === 'seated') {
          syncStoolVisuals();
        } else {
          const clamped = clampPosition(petState.x, petState.y);
          petState.x = clamped.x;
          petState.y = clamped.y;
          renderActorTransform();
          syncStoolVisuals();
        }
      });
    };

    window.addEventListener('scroll', scheduleViewportSync, { passive: true });
    window.addEventListener('resize', scheduleViewportSync, { passive: true });
    $('dock-stool')?.addEventListener('transitionend', (e) => {
      if (e.propertyName === 'transform' && petState.mode === 'seated' && petState.seatHost === 'dock') {
        const seatPt = getStoolSeatPoint('dock');
        petState.x = seatPt.x;
        petState.y = seatPt.y;
        renderActorTransform();
      }
    });
    window.addEventListener('pointerdown', () => {
      petState.lastInteractionAt = Date.now();
      // 若浏览器初始限制了无交互自动播放，首次点击后自动恢复活体动画播放
      if (petState.useVideo && petState.videoReady && !document.hidden) {
        const front = player.frontEl();
        if (front && front.paused) {
          front.play().catch(() => {});
        }
      }
    }, { passive: true });

    document.addEventListener('visibilitychange', () => {
      if (document.hidden) {
        if (petState.mode !== 'seated') returnToStool({ immediate: true, silent: true });
        player.frontEl()?.pause();
      } else if (petState.useVideo && petState.videoReady) {
        player.frontEl()?.play().catch(() => {});
      }
    });

    setupPointerInteractions();
    syncStoolVisuals();
    // 等待 .tab-panel.active 的 200ms 入场动画稳定后再次校准小岛锚点坐标
    setTimeout(() => {
      if (petState.mode === 'seated') syncStoolVisuals();
    }, 260);

    // 启动首段透明呼吸待机动画，首帧就绪后立即无缝接管小岛舞台
    if (petState.useVideo) {
      player.play('idle_breathe', { loop: true });
      // 开场 2.4 秒后迎宾轻挥一次手或屈膝礼，让用户一进页面就能看到灵动动画！
      setTimeout(() => {
        if (petState.mode === 'seated' && !petState.busyReaction && !petState.sleepPhase && !document.hidden) {
          performAct('act_curtsy', { sayLine: true });
        }
      }, 2400);
    }

    scheduleNextAutonomy();
  }

  window.DafeiyuPet = {
    init,
    react,
    syncQuota,
    onTabChange,
    onBackdropChange,
    returnToStool,
    roamOnce,
    performAct,
    enterSleep,
    wakeUp,
    setEnabled,
    isEnabled: () => petState.enabled,
  };
})();
