<script setup lang="ts">
import { onMounted, onBeforeUnmount, ref, watch } from 'vue'
import * as THREE from 'three'
import { GLTFLoader } from 'three/examples/jsm/loaders/GLTFLoader.js'
import { MeshSurfaceSampler } from 'three/examples/jsm/math/MeshSurfaceSampler.js'
import { mergeGeometries } from 'three/examples/jsm/utils/BufferGeometryUtils.js'
import { useSiteExperience } from '../composables/useSiteExperience'

export type VisualMode = 'moss' | 'gold' | 'crystal'

const { theme, playPulse } = useSiteExperience()

const props = withDefaults(
  defineProps<{
    visualMode?: VisualMode
  }>(),
  {
    visualMode: 'moss',
  },
)

const emit = defineEmits<{
  (e: 'burst', payload: { activeRatio: number }): void
}>()

const containerRef = ref<HTMLDivElement | null>(null)
const currentMode = ref<VisualMode>(props.visualMode)

watch(
  () => props.visualMode,
  (m) => {
    currentMode.value = m
  },
)

onMounted(async () => {
  const container = containerRef.value
  if (!container) return

  let isDisposed = false

  const width = container.clientWidth || window.innerWidth
  const height = container.clientHeight || window.innerHeight

  const scene = new THREE.Scene()
  scene.fog = new THREE.Fog(0xe4e8ec, 24, 62)

  const camera = new THREE.PerspectiveCamera(36, width / height, 0.1, 140)

  let renderer: THREE.WebGLRenderer
  try {
    renderer = new THREE.WebGLRenderer({
      antialias: true,
      alpha: true,
      powerPreference: 'high-performance',
    })
  } catch {
    return
  }

  // Cap DPR to 1.5 so 3x Retina displays render effortlessly at smooth 60fps
  renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 1.5))
  renderer.setSize(width, height)
  renderer.setClearColor(0x000000, 0)
  renderer.toneMapping = THREE.ACESFilmicToneMapping
  renderer.toneMappingExposure = 1.08
  container.appendChild(renderer.domElement)

  // Fast 3-point studio lighting (avoids heavy PMREM shader bake stall on load)
  const hemiLight = new THREE.HemisphereLight(0xfbfcfd, 0x4b5563, 1.15)
  scene.add(hemiLight)

  const keyLight = new THREE.DirectionalLight(0xfffaf0, 2.35)
  keyLight.position.set(8, 16, 12)
  scene.add(keyLight)

  const rimLight = new THREE.DirectionalLight(0xdbeafe, 1.25)
  rimLight.position.set(-14, 9, -9)
  scene.add(rimLight)

  const fillLight = new THREE.DirectionalLight(0xe7dcc8, 0.65)
  fillLight.position.set(-5, -8, 10)
  scene.add(fillLight)

  const treeGroup = new THREE.Group()
  scene.add(treeGroup)

  // Compact airborne moss spores
  const isPhoneInit = width < 640
  const lowCores = typeof navigator !== 'undefined' && (navigator.hardwareConcurrency || 8) <= 4
  const sporeCount = isPhoneInit ? 140 : 220
  const sporePos = new Float32Array(sporeCount * 3)
  const sporeVel = new Float32Array(sporeCount * 3)
  const sporeLife = new Float32Array(sporeCount)
  for (let i = 0; i < sporeCount; i++) {
    sporeLife[i] = Math.random()
    sporePos[i * 3] = (Math.random() - 0.5) * 20
    sporePos[i * 3 + 1] = -8 + Math.random() * 7
    sporePos[i * 3 + 2] = (Math.random() - 0.5) * 3
    sporeVel[i * 3] = (Math.random() - 0.5) * 0.008
    sporeVel[i * 3 + 1] = 0.016 + Math.random() * 0.026
    sporeVel[i * 3 + 2] = (Math.random() - 0.5) * 0.008
  }

  const sporeSprite = document.createElement('canvas')
  sporeSprite.width = 24
  sporeSprite.height = 24
  const sCtx = sporeSprite.getContext('2d')!
  const sg = sCtx.createRadialGradient(12, 12, 1, 12, 12, 11)
  sg.addColorStop(0, 'rgba(255,255,255,1)')
  sg.addColorStop(0.5, 'rgba(255,255,255,0.6)')
  sg.addColorStop(1, 'rgba(255,255,255,0)')
  sCtx.fillStyle = sg
  sCtx.fillRect(0, 0, 24, 24)
  const sporeTex = new THREE.CanvasTexture(sporeSprite)

  const sporeGeo = new THREE.BufferGeometry()
  sporeGeo.setAttribute('position', new THREE.BufferAttribute(sporePos, 3))
  const sporeMat = new THREE.PointsMaterial({
    map: sporeTex,
    color: 0x354a24,
    size: 0.1,
    transparent: true,
    opacity: 0.42,
    depthWrite: false,
  })
  const spores = new THREE.Points(sporeGeo, sporeMat)
  treeGroup.add(spores)

  // Theme watcher (after sporeMat & lights initialized)
  watch(
    theme,
    (t) => {
      const isCinema = t === 'cinema'
      scene.fog = new THREE.Fog(isCinema ? 0x09090b : 0xe4e8ec, 24, 62)
      renderer.toneMappingExposure = isCinema ? 1.2 : 1.08
      keyLight.intensity = isCinema ? 2.55 : 2.35
      rimLight.color.setHex(isCinema ? 0xf3d999 : 0xdbeafe)
      rimLight.intensity = isCinema ? 1.5 : 1.25
      sporeMat.color.setHex(isCinema ? 0xf3d999 : 0x354a24)
    },
    { immediate: true },
  )

  // =========================================================================
  // Adaptive Instance Budget for Lightweight 60fps on Laptops & Mobile
  // =========================================================================
  const maxAniso = Math.min(4, renderer.capabilities.getMaxAnisotropy())
  const loader = new GLTFLoader()

  const branchMeshes: THREE.Mesh[] = []
  let mossInstanced: THREE.InstancedMesh | null = null
  const mossCount = isPhoneInit ? 2600 : lowCores ? 5200 : 7600
  const mPosX = new Float32Array(mossCount)
  const mPosY = new Float32Array(mossCount)
  const mPosZ = new Float32Array(mossCount)
  const mQuatX = new Float32Array(mossCount)
  const mQuatY = new Float32Array(mossCount)
  const mQuatZ = new Float32Array(mossCount)
  const mQuatW = new Float32Array(mossCount)
  const mScale = new Float32Array(mossCount)
  const mGrowth = new Float32Array(mossCount)
  const mRenderedG = new Float32Array(mossCount)
  const mOrganic = new Float32Array(mossCount)
  const mColorSeed = new Float32Array(mossCount)

  const palettes: Record<VisualMode, THREE.Color[]> = {
    moss: [
      new THREE.Color('#3d611c'),
      new THREE.Color('#537a27'),
      new THREE.Color('#6f9642'),
      new THREE.Color('#8bb34e'),
      new THREE.Color('#abd162'),
      new THREE.Color('#c6e37d'),
    ],
    gold: [
      new THREE.Color('#8c5f18'),
      new THREE.Color('#ad7921'),
      new THREE.Color('#ca922c'),
      new THREE.Color('#e3af42'),
      new THREE.Color('#f7d87c'),
    ],
    crystal: [
      new THREE.Color('#2f7356'),
      new THREE.Color('#4a946e'),
      new THREE.Color('#6fb579'),
      new THREE.Color('#b69e4a'),
      new THREE.Color('#ecd17f'),
    ],
  }

  function applyMossTint(mode: VisualMode) {
    if (!mossInstanced) return
    const pal = palettes[mode]
    for (let i = 0; i < mossCount; i++) {
      const idx = Math.floor(mColorSeed[i] * pal.length) % pal.length
      mossInstanced.setColorAt(i, pal[idx])
    }
    if (mossInstanced.instanceColor) mossInstanced.instanceColor.needsUpdate = true
  }

  watch(currentMode, (m) => {
    applyMossTint(m)
  })

  const enhanceBarkMaterial = (mat: THREE.Material) => {
    const std = mat as THREE.MeshStandardMaterial
    if (std.map) std.map.anisotropy = maxAniso
    if (std.normalMap) {
      std.normalMap.anisotropy = maxAniso
      std.normalScale.set(1.35, 1.35)
    }
    if (std.roughnessMap) std.roughnessMap.anisotropy = maxAniso
    std.needsUpdate = true
  }

  const loadedDisposables: Array<{ dispose: () => void }> = []
  const yieldFrame = () => new Promise<void>((r) => window.setTimeout(r, 0))

  try {
    const [trunkGltf, branchesGltf, mossGltf] = await Promise.all([
      loader.loadAsync('./models/dead_tree_trunk_02/dead_tree_trunk_02_1k.gltf'),
      isPhoneInit
        ? Promise.resolve(null)
        : loader.loadAsync('./models/dry_branches_medium_01/dry_branches_medium_01_1k.gltf'),
      loader.loadAsync('./models/moss_01/moss_01_1k.gltf'),
    ])

    if (!isDisposed) {
      let rawTrunk: THREE.Mesh | null = null
      trunkGltf.scene.traverse((obj) => {
        if ((obj as THREE.Mesh).isMesh && !rawTrunk) rawTrunk = obj as THREE.Mesh
      })

      if (rawTrunk) {
        const mainTrunk = (rawTrunk as THREE.Mesh).clone()
        enhanceBarkMaterial(mainTrunk.material as THREE.Material)
        mainTrunk.scale.setScalar(6.35)
        mainTrunk.rotation.set(0.16, 0.1, 0.3)
        mainTrunk.position.set(5.0, -5.85, 0.55)
        mainTrunk.updateMatrix()
        treeGroup.add(mainTrunk)
        branchMeshes.push(mainTrunk)

        const leftTrunk = (rawTrunk as THREE.Mesh).clone()
        leftTrunk.scale.setScalar(5.55)
        leftTrunk.rotation.set(0.22, Math.PI + 0.12, -0.42)
        leftTrunk.position.set(-10.8, -6.05, -1.25)
        leftTrunk.updateMatrix()
        treeGroup.add(leftTrunk)
        branchMeshes.push(leftTrunk)
      }

      if (branchesGltf) {
        const subNodes: THREE.Mesh[] = []
        branchesGltf.scene.traverse((obj) => {
          if ((obj as THREE.Mesh).isMesh) {
            subNodes.push(obj as THREE.Mesh)
          }
        })

        const pickLimbA = subNodes[2] || subNodes[0]
        if (pickLimbA) {
          const limbA = pickLimbA.clone()
          limbA.geometry = limbA.geometry.clone()
          limbA.geometry.center()
          enhanceBarkMaterial(limbA.material as THREE.Material)
          limbA.scale.setScalar(8.4)
          limbA.rotation.set(0.24, Math.PI * 0.48, -0.05)
          limbA.position.set(-11.2, -5.65, -0.95)
          limbA.updateMatrix()
          treeGroup.add(limbA)
          branchMeshes.push(limbA)
        }
      }

      const mossPieces: THREE.BufferGeometry[] = []
      let mossBaseMaterial: THREE.MeshStandardMaterial | null = null

      mossGltf.scene.traverse((obj) => {
        const m = obj as THREE.Mesh
        if (m.isMesh) {
          if (!mossBaseMaterial) {
            mossBaseMaterial = (m.material as THREE.MeshStandardMaterial).clone()
          }
          if (
            m.name.includes('moss_01_a') ||
            m.name.includes('moss_01_d') ||
            mossPieces.length < 2
          ) {
            mossPieces.push(m.geometry.clone())
          }
        }
      })

      if (mossPieces.length > 0 && mossBaseMaterial) {
        // 2-blade orthogonal cluster saves 33% vertex load while keeping plush volume
        const crossedGeos: THREE.BufferGeometry[] = []
        for (let c = 0; c < 2; c++) {
          const g = mossPieces[c % mossPieces.length].clone()
          g.computeBoundingBox()
          const bb = g.boundingBox!
          const cx = (bb.min.x + bb.max.x) * 0.5
          const cz = (bb.min.z + bb.max.z) * 0.5
          g.translate(-cx, -bb.min.y - 0.002, -cz)
          g.rotateX((c - 0.5) * 0.14)
          g.rotateY(c * (Math.PI * 0.5))
          crossedGeos.push(g)
        }
        const mergedMossGeo = mergeGeometries(crossedGeos, false)
        for (const cg of crossedGeos) cg.dispose()

        const mossMat = mossBaseMaterial as THREE.MeshStandardMaterial
        mossMat.transparent = false
        mossMat.alphaTest = 0.36
        mossMat.side = THREE.DoubleSide
        mossMat.roughness = 0.92
        mossMat.metalness = 0.0
        if (mossMat.map) mossMat.map.anisotropy = maxAniso
        mossMat.needsUpdate = true

        mossInstanced = new THREE.InstancedMesh(mergedMossGeo, mossMat, mossCount)
        mossInstanced.instanceMatrix.setUsage(THREE.DynamicDrawUsage)
        treeGroup.add(mossInstanced)
        loadedDisposables.push(mergedMossGeo, mossMat)

        // Build sampler ONCE for trunk geometry (mainTrunk & leftTrunk share identical mesh, saving 50% CPU!)
        await yieldFrame()
        if (isDisposed || branchMeshes.length === 0) return

        const trunkSampler = new MeshSurfaceSampler(branchMeshes[0]).build()
        const limbSampler = branchMeshes.length > 2 ? new MeshSurfaceSampler(branchMeshes[2]).build() : null

        const sPos = new THREE.Vector3()
        const sNorm = new THREE.Vector3()
        const upVec = new THREE.Vector3(0, 1, 0)
        const nMatrix = new THREE.Matrix3()
        const baseQuat = new THREE.Quaternion()
        const twistQuat = new THREE.Quaternion()
        const initDummy = new THREE.Object3D()

        for (let i = 0; i < mossCount; i++) {
          if (i > 0 && i % 1600 === 0) {
            await yieldFrame()
            if (isDisposed) return
          }
          const isUndercoat = i % 3 === 0
          const pickMod = i % 20
          let mesh: THREE.Mesh
          let sampler: MeshSurfaceSampler
          if (pickMod < 12 || branchMeshes.length === 1) {
            mesh = branchMeshes[0]
            sampler = trunkSampler
          } else if (pickMod < 18 || !limbSampler) {
            mesh = branchMeshes[1]
            sampler = trunkSampler
          } else {
            mesh = branchMeshes[2]
            sampler = limbSampler
          }

          nMatrix.getNormalMatrix(mesh.matrix)
          for (let attempt = 0; attempt < 9; attempt++) {
            sampler.sample(sPos, sNorm)
            sPos.applyMatrix4(mesh.matrix)
            sNorm.applyMatrix3(nMatrix).normalize()
            if (sNorm.y > -0.04 && sNorm.z > -0.45) break
          }

          mPosX[i] = sPos.x - sNorm.x * (isUndercoat ? 0.032 : 0.015)
          mPosY[i] = sPos.y - sNorm.y * (isUndercoat ? 0.032 : 0.015)
          mPosZ[i] = sPos.z - sNorm.z * (isUndercoat ? 0.032 : 0.015)

          sNorm.lerp(upVec, isUndercoat ? 0.28 : 0.48).normalize()
          baseQuat.setFromUnitVectors(upVec, sNorm)
          twistQuat.setFromAxisAngle(upVec, Math.random() * Math.PI * 2)
          baseQuat.multiply(twistQuat)
          mQuatX[i] = baseQuat.x
          mQuatY[i] = baseQuat.y
          mQuatZ[i] = baseQuat.z
          mQuatW[i] = baseQuat.w

          mScale[i] = isUndercoat ? 10.2 + Math.random() * 6.5 : 11.4 + Math.random() * 9.0
          mOrganic[i] =
            Math.sin(sPos.x * 1.15 + sPos.z * 1.3) * 0.62 +
            Math.cos(sPos.x * 2.4 - sPos.y * 1.9) * 0.4 +
            Math.sin(sPos.z * 3.8 + sPos.x * 0.5) * 0.25

          const initDistR = Math.hypot(sPos.x - 1.8, sPos.y + 5.7)
          const initDistL = Math.hypot(sPos.x + 10.2, sPos.y + 5.7)
          const seedR = initDistR < 4.2 ? Math.max(0, 1 - initDistR / 4.2) : 0
          const seedL = initDistL < 3.6 ? Math.max(0, 1 - initDistL / 3.6) * 0.9 : 0
          const g0 = Math.max(seedR, seedL) * (0.74 + Math.random() * 0.26)
          mGrowth[i] = g0
          mRenderedG[i] = -1
          mColorSeed[i] = isUndercoat ? Math.random() * 0.35 : 0.3 + Math.random() * 0.7

          // Initialize GPU instance buffer cleanly once
          initDummy.position.set(mPosX[i], mPosY[i], mPosZ[i])
          initDummy.quaternion.copy(baseQuat)
          initDummy.scale.setScalar(g0 < 0.004 ? 0.0001 : g0 * mScale[i])
          initDummy.updateMatrix()
          mossInstanced.setMatrixAt(i, initDummy.matrix)
        }
        mossInstanced.instanceMatrix.needsUpdate = true
        applyMossTint(currentMode.value)
      }
    }
  } catch {
    // Graceful noop if WebGL model asset fails offline
  }

  // =========================================================================
  // 5. RESPONSIVE CAMERA, TOUCH INPUT & SCROLL AUTO-PAUSE LOOP
  // =========================================================================
  const raycaster = new THREE.Raycaster()
  const pointerNdc = new THREE.Vector2(99, 99)
  const target3D = new THREE.Vector3(1.2, -5.6, 0.9)
  const smoothTarget3D = new THREE.Vector3(1.2, -5.6, 0.9)
  const hitPlane = new THREE.Plane(new THREE.Vector3(0, 0.22, 1).normalize(), 5.6)
  const planeHit = new THREE.Vector3()

  let baseCamY = 1.15
  let baseCamZ = 18.2
  let baseLookY = -1.85
  let pointerActive = false
  let targetCamX = 0
  let targetCamY = 1.15
  let scrollProgress = 0
  let waveProgress = -1
  let sporeCursor = 0
  let frameCounter = 0
  let isLoopPaused = false

  function applyResponsiveCamera(w: number, h: number) {
    const isPhone = w < 640
    const isTablet = w >= 640 && w < 1024
    camera.fov = isPhone ? 46 : isTablet ? 40 : 36
    baseCamY = isPhone ? 1.45 : isTablet ? 1.25 : 1.15
    baseCamZ = isPhone ? 23.0 : isTablet ? 19.8 : 18.2
    baseLookY = isPhone ? -2.25 : isTablet ? -2.0 : -1.85
    camera.aspect = w / Math.max(1, h)
    camera.updateProjectionMatrix()
    if (!pointerActive) targetCamY = baseCamY
  }
  applyResponsiveCamera(width, height)
  camera.position.set(0, baseCamY, baseCamZ)
  camera.lookAt(0, baseLookY, 0)

  const dummy = new THREE.Object3D()

  function emitSporesAround(origin: THREE.Vector3, count = 3) {
    for (let k = 0; k < count; k++) {
      const idx = sporeCursor % sporeCount
      sporeCursor++
      const i3 = idx * 3
      sporePos[i3] = origin.x + (Math.random() - 0.5) * 2.6
      sporePos[i3 + 1] = origin.y + Math.random() * 0.8
      sporePos[i3 + 2] = origin.z + (Math.random() - 0.5) * 1.4
      sporeVel[i3] = (Math.random() - 0.5) * 0.009
      sporeVel[i3 + 1] = 0.018 + Math.random() * 0.032
      sporeVel[i3 + 2] = (Math.random() - 0.5) * 0.009
      sporeLife[idx] = 1.0
    }
  }

  function updateTargetFromPointer(clientX: number, clientY: number) {
    if (scrollProgress >= 1.12) return
    const w = window.innerWidth || 1
    const h = window.innerHeight || 1
    pointerNdc.x = (clientX / w) * 2 - 1
    pointerNdc.y = -(clientY / h) * 2 + 1
    targetCamX = pointerNdc.x * 1.05
    targetCamY = baseCamY + pointerNdc.y * 0.55
    pointerActive = true

    raycaster.setFromCamera(pointerNdc, camera)
    if (branchMeshes.length > 0) {
      const barkHits = raycaster.intersectObjects(branchMeshes, false)
      if (barkHits.length > 0) {
        target3D.copy(barkHits[0].point)
        emitSporesAround(target3D, 3)
        return
      }
    }
    if (raycaster.ray.intersectPlane(hitPlane, planeHit)) {
      target3D.copy(planeHit)
      emitSporesAround(target3D, 1)
    }
  }

  function onPointerMove(e: MouseEvent) {
    updateTargetFromPointer(e.clientX, e.clientY)
  }

  function onTouchMove(e: TouchEvent) {
    if (e.touches && e.touches.length > 0) {
      updateTargetFromPointer(e.touches[0].clientX, e.touches[0].clientY)
    }
  }

  function onClick(e: MouseEvent) {
    if (scrollProgress >= 1.12) return
    updateTargetFromPointer(e.clientX, e.clientY)
    waveProgress = 0
    emitSporesAround(target3D, 18)
    playPulse()
  }

  const clock = new THREE.Clock()
  let rafId = 0

  function syncActiveState() {
    if (!container || isDisposed) return
    const shouldPause = document.hidden || scrollProgress >= 1.15
    if (shouldPause && !isLoopPaused) {
      isLoopPaused = true
      container.style.opacity = '0'
      if (rafId) {
        window.cancelAnimationFrame(rafId)
        rafId = 0
      }
    } else if (!shouldPause && isLoopPaused) {
      isLoopPaused = false
      container.style.opacity = '1'
      clock.getDelta()
      if (!rafId && !isDisposed) {
        rafId = window.requestAnimationFrame(animate)
      }
    }
  }

  function onScroll() {
    const vh = window.innerHeight || 900
    scrollProgress = Math.min(1.5, Math.max(0, (window.scrollY || 0) / vh))
    syncActiveState()
  }

  function onResize() {
    if (!container || isDisposed) return
    const w = container.clientWidth || window.innerWidth
    const h = container.clientHeight || window.innerHeight
    applyResponsiveCamera(w, h)
    renderer.setSize(w, h)
  }

  window.addEventListener('mousemove', onPointerMove, { passive: true })
  window.addEventListener('touchstart', onTouchMove, { passive: true })
  window.addEventListener('touchmove', onTouchMove, { passive: true })
  window.addEventListener('click', onClick, { passive: true })
  window.addEventListener('scroll', onScroll, { passive: true })
  window.addEventListener('resize', onResize)
  document.addEventListener('visibilitychange', syncActiveState)

  const animate = () => {
    if (isDisposed || isLoopPaused) {
      rafId = 0
      return
    }
    const elapsed = clock.getElapsedTime()
    frameCounter++

    camera.position.x += (targetCamX - camera.position.x) * 0.055
    camera.position.y += (targetCamY - scrollProgress * 1.1 - camera.position.y) * 0.055
    camera.position.z += (baseCamZ - camera.position.z) * 0.06
    camera.lookAt(0, baseLookY - scrollProgress * 2.1, 0)

    treeGroup.position.y = -scrollProgress * 9.2
    treeGroup.visible = scrollProgress < 1.15

    if (!pointerActive) {
      const u = Math.sin(elapsed * 0.45) * 0.5 + 0.5
      target3D.set(
        THREE.MathUtils.lerp(-4.2, 9.8, u),
        THREE.MathUtils.lerp(-7.2, -3.9, u),
        0.7,
      )
    }
    smoothTarget3D.lerp(target3D, 0.16)

    if (waveProgress >= 0) {
      waveProgress += 0.024
      if (waveProgress > 1.3) waveProgress = -1
    }
    const waveX = -20 + waveProgress * 40

    if (mossInstanced) {
      const proxRadius = 4.45
      const proxRadiusSq = proxRadius * proxRadius
      let activeTotal = 0
      let dirty = false

      for (let i = 0; i < mossCount; i++) {
        const px = mPosX[i]
        const py = mPosY[i]
        const pz = mPosZ[i]

        const dx = px - smoothTarget3D.x
        const dy = py - smoothTarget3D.y
        const dz = pz - smoothTarget3D.z
        const distSq = dx * dx + dy * dy + dz * dz

        let targetG = 0
        if (distSq < proxRadiusSq) {
          const eff = Math.sqrt(distSq) + mOrganic[i] * 0.72
          if (eff < proxRadius) {
            const t = Math.max(0, Math.min(1, 1 - eff / proxRadius))
            targetG = t * t * (3 - 2 * t)
          }
        }

        if (waveProgress >= 0) {
          const wd = Math.abs(px - waveX) + mOrganic[i] * 0.58
          if (wd < 3.2) {
            targetG = Math.max(targetG, Math.max(0, 1 - wd / 3.2))
          }
        }

        if (targetG > mGrowth[i]) {
          mGrowth[i] += (targetG - mGrowth[i]) * 0.22
        } else if (mGrowth[i] > 0) {
          mGrowth[i] = Math.max(0, mGrowth[i] - 0.004)
        }

        const g = mGrowth[i]
        if (g > 0.12) activeTotal++

        // Only recalculate GPU matrix when growth visibly changed (eliminates ~80% matrix math!)
        if (Math.abs(g - mRenderedG[i]) > 0.003 || (g > 0.1 && ((i + frameCounter) & 7) === 0)) {
          mRenderedG[i] = g
          dummy.position.set(px, py, pz)
          dummy.quaternion.set(mQuatX[i], mQuatY[i], mQuatZ[i], mQuatW[i])
          dummy.scale.setScalar(
            g < 0.004
              ? 0.0001
              : g * mScale[i] * (1 + 0.035 * Math.sin(elapsed * 1.3 + px)),
          )
          dummy.updateMatrix()
          mossInstanced.setMatrixAt(i, dummy.matrix)
          dirty = true
        }
      }

      if (dirty) mossInstanced.instanceMatrix.needsUpdate = true

      if (frameCounter % 12 === 0) {
        emit('burst', { activeRatio: Math.min(100, Math.round((activeTotal / mossCount) * 340)) })
      }
    }

    for (let i = 0; i < sporeCount; i++) {
      const i3 = i * 3
      sporePos[i3] += sporeVel[i3] + Math.sin(elapsed * 1.3 + i) * 0.002
      sporePos[i3 + 1] += sporeVel[i3 + 1]
      sporePos[i3 + 2] += sporeVel[i3 + 2]
      sporeLife[i] -= 0.007
      if (sporeLife[i] <= 0) {
        sporeLife[i] = 1.0
        sporePos[i3] = smoothTarget3D.x + (Math.random() - 0.5) * 9
        sporePos[i3 + 1] = smoothTarget3D.y + (Math.random() - 0.5) * 1.4
        sporePos[i3 + 2] = (Math.random() - 0.5) * 2.5
      }
    }
    sporeGeo.attributes.position.needsUpdate = true

    renderer.render(scene, camera)
    rafId = window.requestAnimationFrame(animate)
  }

  onScroll()
  if (!isLoopPaused) {
    rafId = window.requestAnimationFrame(animate)
  }

  onBeforeUnmount(() => {
    isDisposed = true
    if (rafId) window.cancelAnimationFrame(rafId)
    window.removeEventListener('mousemove', onPointerMove)
    window.removeEventListener('touchstart', onTouchMove)
    window.removeEventListener('touchmove', onTouchMove)
    window.removeEventListener('click', onClick)
    window.removeEventListener('scroll', onScroll)
    window.removeEventListener('resize', onResize)
    document.removeEventListener('visibilitychange', syncActiveState)
    for (const bm of branchMeshes) {
      bm.geometry.dispose()
      if (Array.isArray(bm.material)) bm.material.forEach((m) => m.dispose())
      else bm.material.dispose()
    }
    for (const d of loadedDisposables) d.dispose()
    sporeTex.dispose()
    sporeGeo.dispose()
    sporeMat.dispose()
    renderer.dispose()
    if (renderer.domElement.parentElement === container) {
      container.removeChild(renderer.domElement)
    }
  })
})
</script>

<template>
  <div
    ref="containerRef"
    class="pointer-events-none fixed inset-0 z-0 h-screen w-screen overflow-hidden transition-opacity duration-200"
    aria-hidden="true"
  />
</template>
