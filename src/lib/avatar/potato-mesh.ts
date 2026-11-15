import * as THREE from 'three';

export type VisemeName = 'rest' | 'happy' | 'open' | 'pursed' | 'smirk';

export interface PotatoAvatar3D {
  group: THREE.Group;
  bodyMesh: THREE.Mesh;
  leftEyeGroup: THREE.Group;
  rightEyeGroup: THREE.Group;
  leftPupil: THREE.Mesh;
  rightPupil: THREE.Mesh;
  mouthMesh: THREE.Mesh;
  sproutGroup: THREE.Group;
  leftEyebrow: THREE.Mesh;
  rightEyebrow: THREE.Mesh;
  leftArm: THREE.Group;
  rightArm: THREE.Group;
  setViseme(name: VisemeName, influence: number): void;
  resetVisemes(): void;
  setBlink(blinkFactor: number): void; // 0 = open, 1 = closed
  setGaze(x: number, y: number): void; // -1 to 1
  setEyebrows(expression: string): void;
  setArmGesture(gesture: 'rest' | 'talking' | 'wave' | 'idle', t: number): void;
  updateSprout(dt: number, externalTiltZ?: number): void;
  nod(durationMs?: number): void;
  reactBargeIn(durationMs?: number): void;
  updateReactions(dt: number): {
    nodPitchX: number;
    bargeInTiltZ: number;
    bargeInActive: boolean;
  };
  dispose(): void;
}

/**
 * Procedural pseudo-random 3D noise for organic potato lumps and eye dimples.
 */
function potatoNoise(x: number, y: number, z: number): number {
  // Harmonic low and mid frequency organic variations
  const n1 = Math.sin(x * 2.3 + y * 1.9) * Math.cos(y * 2.1 + z * 2.4) * 0.035;
  const n2 = Math.sin(x * 4.7 + z * 3.8) * Math.cos(z * 4.3 + x * 3.1) * 0.018;
  const n3 = Math.cos(x * 7.1 + y * 5.9) * Math.sin(y * 6.3 + z * 6.7) * 0.008;

  // Lumpy bottom asymmetry
  const bottomLump = y < -0.2 ? Math.sin((y + 0.2) * 3.5) * 0.022 : 0;

  // Eye dimples: subtle organic indents where eyes sit (x approx +-0.24, y approx 0.08, z approx 0.71)
  const leftEyeDist = Math.hypot(x + 0.24, y - 0.08, z - 0.71);
  const rightEyeDist = Math.hypot(x - 0.24, y - 0.08, z - 0.71);
  const dimpleLeft = Math.max(0, 0.20 - leftEyeDist) * -0.07;
  const dimpleRight = Math.max(0, 0.20 - rightEyeDist) * -0.07;

  return n1 + n2 + n3 + bottomLump + dimpleLeft + dimpleRight;
}

/**
 * Generate a procedural bump map canvas texture for subtle skin pores, micro-bumps,
 * and cute organic facial micro-freckles.
 */
function createPotatoBumpTexture(): THREE.CanvasTexture | null {
  if (typeof document === 'undefined') return null;
  if (typeof process !== 'undefined' && process.env?.NODE_ENV === 'test') return null;
  try {
    const canvas = document.createElement('canvas');
    if (typeof canvas.getContext !== 'function') return null;
    canvas.width = 256;
    canvas.height = 256;
    const ctx = canvas.getContext('2d');
    if (!ctx) return null;

    // Mid-gray neutral base
    ctx.fillStyle = '#808080';
    ctx.fillRect(0, 0, 256, 256);

    // Micro-pores and subtle baked potato skin texture
    for (let i = 0; i < 900; i++) {
      const px = Math.random() * 256;
      const py = Math.random() * 256;
      const r = Math.random() * 1.5 + 0.4;
      const shade = Math.floor(Math.random() * 45 + 55); // subtle darker pits
      ctx.fillStyle = `rgb(${shade}, ${shade}, ${shade})`;
      ctx.beginPath();
      ctx.arc(px, py, r, 0, Math.PI * 2);
      ctx.fill();
    }

    // Cute micro-freckles clusters across cheek and nose zones
    const freckleClusters = [
      { cx: 85, cy: 140, spread: 22, count: 28 }, // left cheek cluster
      { cx: 171, cy: 140, spread: 22, count: 28 }, // right cheek cluster
      { cx: 128, cy: 125, spread: 16, count: 18 }, // nose bridge
    ];

    for (const cluster of freckleClusters) {
      for (let i = 0; i < cluster.count; i++) {
        const angle = Math.random() * Math.PI * 2;
        const dist = Math.pow(Math.random(), 0.8) * cluster.spread;
        const fx = cluster.cx + Math.cos(angle) * dist;
        const fy = cluster.cy + Math.sin(angle) * dist;
        const fr = Math.random() * 1.8 + 0.8;
        const darkShade = Math.floor(Math.random() * 30 + 35);
        ctx.fillStyle = `rgb(${darkShade}, ${darkShade}, ${darkShade})`;
        ctx.beginPath();
        ctx.arc(fx, fy, fr, 0, Math.PI * 2);
        ctx.fill();
      }
    }

    const texture = new THREE.CanvasTexture(canvas);
    texture.wrapS = THREE.RepeatWrapping;
    texture.wrapT = THREE.RepeatWrapping;
    texture.repeat.set(2, 2);
    return texture;
  } catch {
    return null;
  }
}

/**
 * Procedural curved 3D leaf geometry with volume, tapered tip, and central vein crease.
 */
function createLeafGeometry(): THREE.BufferGeometry {
  const leafGeo = new THREE.SphereGeometry(0.08, 16, 12);
  leafGeo.scale(0.55, 1.1, 0.12);
  const pos = leafGeo.attributes.position;
  for (let i = 0; i < pos.count; i++) {
    const lx = pos.getX(i);
    const ly = pos.getY(i);
    const lz = pos.getZ(i);
    const t = (ly + 0.088) / 0.176; // normalized 0 (base) to 1 (tip)

    // Narrow base, full midsection, tapered delicate tip
    const widthFactor =
      t < 0.3
        ? 0.3 + (t / 0.3) * 0.7
        : Math.max(0.05, 1.0 - Math.pow((t - 0.3) / 0.7, 1.6) * 0.95);

    // Center crease vein fold
    const crease = -Math.abs(lx) * 0.4;
    // Arch curvature
    const arch = Math.sin(t * Math.PI) * 0.028;

    pos.setXYZ(i, lx * widthFactor, ly, lz + crease + arch);
  }
  leafGeo.computeVertexNormals();
  return leafGeo;
}

/**
 * Procedural tapered curved eyebrow geometry conforming to potato face curvature.
 */
function createEyebrowGeometry(isLeft: boolean): THREE.BufferGeometry {
  // Left brow: thicker at positive X (inner face), tapering towards negative X (outer temple)
  // Right brow: thicker at negative X (inner face), tapering towards positive X (outer temple)
  const radiusTop = isLeft ? 0.010 : 0.015;
  const radiusBottom = isLeft ? 0.015 : 0.010;

  const browGeo = new THREE.CylinderGeometry(radiusTop, radiusBottom, 0.13, 12, 8);
  browGeo.rotateZ(Math.PI / 2);

  const pos = browGeo.attributes.position;
  for (let i = 0; i < pos.count; i++) {
    const bx = pos.getX(i);
    const by = pos.getY(i);
    const bz = pos.getZ(i);

    // Curved arch: center raised
    const arch = (1.0 - Math.pow(bx / 0.065, 2)) * 0.016;
    // Surface contour: curves backwards along potato curvature
    const surfaceCurve = -Math.pow(bx / 0.065, 2) * 0.012;

    pos.setXYZ(i, bx, by + arch, bz + surfaceCurve);
  }
  browGeo.computeVertexNormals();
  return browGeo;
}

/**
 * Build vertices for the mouth ribbon curve.
 * N segments -> (N + 1) * 2 vertices (top & bottom edges).
 */
function generateMouthPositions(viseme: VisemeName): Float32Array {
  const segments = 16;
  const positions = new Float32Array((segments + 1) * 2 * 3);
  let ptr = 0;

  for (let i = 0; i <= segments; i++) {
    const t = -1 + 2 * (i / segments); // -1 to 1

    let x = 0;
    let yMid = -0.10;
    let z = 0.76 - 0.05 * (t * t);
    let halfThickness = 0.012;

    switch (viseme) {
      case 'happy': {
        // Wide joyful smile with lifted corners
        x = t * 0.22;
        yMid = -0.09 + 0.05 * (t * t) - 0.01;
        halfThickness = 0.014;
        break;
      }
      case 'open': {
        // Open talking mouth with an open oval gap
        x = t * 0.17;
        yMid = -0.10;
        halfThickness = 0.013 + 0.042 * (1 - t * t); // opens wide in center
        break;
      }
      case 'pursed': {
        // Pursed thinking mouth: narrow compact line
        x = t * 0.09;
        yMid = -0.10;
        halfThickness = 0.011;
        break;
      }
      case 'smirk': {
        // Asymmetric wry smirk: left side raised, right side neutral
        x = t * 0.18;
        yMid = -0.10 - 0.03 * t + 0.015 * (t * t);
        halfThickness = 0.013;
        break;
      }
      case 'rest':
      default: {
        // Gentle sweet resting smile
        x = t * 0.18;
        yMid = -0.10 + 0.025 * (t * t) - 0.006;
        halfThickness = 0.012;
        break;
      }
    }

    // Top vertex
    positions[ptr++] = x;
    positions[ptr++] = yMid + halfThickness;
    positions[ptr++] = z;

    // Bottom vertex
    positions[ptr++] = x;
    positions[ptr++] = yMid - halfThickness;
    positions[ptr++] = z;
  }

  return positions;
}

/**
 * Builds the enriched 3D Potato avatar figurine with cute sprout, Pixar-style expressive eyes,
 * animated eyebrows, stubby paws, and warm baked skin.
 */
export function createPotatoAvatar(): PotatoAvatar3D {
  const group = new THREE.Group();

  // 1. Procedural 3D Potato Body Mesh - Chubby adorable figurine proportions
  const bodyGeo = new THREE.SphereGeometry(0.75, 48, 36);
  const posAttr = bodyGeo.attributes.position;
  const v = new THREE.Vector3();

  for (let i = 0; i < posAttr.count; i++) {
    v.fromBufferAttribute(posAttr, i);

    // Cute chubby potato proportions: wider bottom, cute round shape
    v.x *= 1.05;
    v.y *= 1.02;
    v.z *= 0.96;

    // Procedural noise distortion on vertices for natural lumps and eye dimples
    const normal = v.clone().normalize();
    const displacement = potatoNoise(v.x, v.y, v.z);
    v.addScaledVector(normal, displacement);

    posAttr.setXYZ(i, v.x, v.y, v.z);
  }
  bodyGeo.computeVertexNormals();

  const bumpTex = createPotatoBumpTexture();
  const bodyMat = new THREE.MeshStandardMaterial({
    color: new THREE.Color('#d49b60'), // Warm golden baked-potato amber
    roughness: 0.74,
    metalness: 0.02,
    bumpMap: bumpTex,
    bumpScale: 0.014,
  });

  const bodyMesh = new THREE.Mesh(bodyGeo, bodyMat);
  bodyMesh.castShadow = true;
  bodyMesh.receiveShadow = true;
  group.add(bodyMesh);

  // 2. Cute Organic Leafy Sprout on Top of Head
  const sproutGroup = new THREE.Group();
  sproutGroup.position.set(0, 0.74, 0.02);

  // Tiny curved green stem
  const stemGeo = new THREE.CylinderGeometry(0.016, 0.026, 0.14, 12, 6);
  stemGeo.translate(0, 0.07, 0); // bottom anchor at 0
  const stemPos = stemGeo.attributes.position;
  for (let i = 0; i < stemPos.count; i++) {
    const y = stemPos.getY(i);
    const frac = y / 0.14;
    const z = stemPos.getZ(i) - frac * frac * 0.035;
    const x = stemPos.getX(i) + Math.sin(frac * Math.PI) * 0.012;
    stemPos.setXYZ(i, x, y, z);
  }
  stemGeo.computeVertexNormals();

  const stemMat = new THREE.MeshStandardMaterial({
    color: 0x5cb85c,
    roughness: 0.35,
    metalness: 0.04,
  });
  const stemMesh = new THREE.Mesh(stemGeo, stemMat);
  sproutGroup.add(stemMesh);

  // Two soft curved green leaves with delicate realistic volume and shading
  const leafMat = new THREE.MeshStandardMaterial({
    color: 0x5cb85c,
    roughness: 0.32,
    metalness: 0.04,
  });

  const leftLeafGeo = createLeafGeometry();
  const leftLeaf = new THREE.Mesh(leftLeafGeo, leafMat);
  leftLeaf.position.set(-0.035, 0.13, -0.01);
  leftLeaf.rotation.set(0.25, -0.35, 0.72);
  leftLeaf.scale.set(1.0, 1.15, 1.0);
  sproutGroup.add(leftLeaf);

  const rightLeafGeo = createLeafGeometry();
  const rightLeaf = new THREE.Mesh(rightLeafGeo, leafMat);
  rightLeaf.position.set(0.032, 0.125, -0.02);
  rightLeaf.rotation.set(-0.30, 0.45, -0.82);
  rightLeaf.scale.set(0.82, 0.95, 0.82);
  sproutGroup.add(rightLeaf);

  group.add(sproutGroup);

  // 3. Pixar / Anime Style Rich Character Eyes
  const eyeWhiteMat = new THREE.MeshStandardMaterial({
    color: 0xfffefb, // Warm ivory sclera
    roughness: 0.12,
    metalness: 0.02,
  });

  const irisMat = new THREE.MeshStandardMaterial({
    color: 0x934e18, // Warm amber/honey chocolate ring
    roughness: 0.14,
    metalness: 0.06,
  });

  const pupilMat = new THREE.MeshStandardMaterial({
    color: 0x120c0a, // Deep obsidian pupil
    roughness: 0.05,
    metalness: 0.14,
  });

  const eyelidMat = new THREE.MeshStandardMaterial({
    color: 0x3a1e0f, // Rich dark chocolate upper eyelid contour
    roughness: 0.65,
  });

  const glintMat = new THREE.MeshBasicMaterial({
    color: 0xffffff,
  });

  const eyeWhiteGeo = new THREE.SphereGeometry(0.145, 24, 20);
  eyeWhiteGeo.scale(1.0, 1.0, 0.6); // Flattened dome

  const irisGeo = new THREE.SphereGeometry(0.098, 24, 16);
  irisGeo.scale(1.0, 1.0, 0.28);

  const pupilGeo = new THREE.SphereGeometry(0.065, 20, 16);
  pupilGeo.scale(1.0, 1.0, 0.35);

  const glintGeo = new THREE.SphereGeometry(0.026, 12, 10);
  const glintSmallGeo = new THREE.SphereGeometry(0.014, 10, 8);
  const glintMicroGeo = new THREE.SphereGeometry(0.008, 8, 6);

  // Eyelid contour arch across upper eye dome
  const eyelidGeo = new THREE.TorusGeometry(0.13, 0.012, 8, 20, Math.PI * 0.72);
  // Center arch at 12 o'clock
  eyelidGeo.rotateZ(0.14 * Math.PI);

  // Left Eye Assembly
  const leftEyeGroup = new THREE.Group();
  leftEyeGroup.position.set(-0.25, 0.08, 0.71);
  leftEyeGroup.rotation.y = -0.10;

  const leftWhite = new THREE.Mesh(eyeWhiteGeo, eyeWhiteMat);
  leftEyeGroup.add(leftWhite);

  const leftEyelid = new THREE.Mesh(eyelidGeo, eyelidMat);
  leftEyelid.position.set(0, 0.03, 0.045);
  leftEyelid.rotation.set(-0.20, 0, 0);
  leftEyeGroup.add(leftEyelid);

  // Left Pupil with Iris and Multi-layered Glints as children (moves smoothly with gaze)
  const leftPupil = new THREE.Mesh(pupilGeo, pupilMat);
  leftPupil.position.set(0, 0, 0.075);

  const leftIris = new THREE.Mesh(irisGeo, irisMat);
  leftIris.position.set(0, 0, -0.012);
  leftPupil.add(leftIris);

  const leftGlint1 = new THREE.Mesh(glintGeo, glintMat);
  leftGlint1.position.set(0.026, 0.026, 0.036);
  leftPupil.add(leftGlint1);

  const leftGlint2 = new THREE.Mesh(glintSmallGeo, glintMat);
  leftGlint2.position.set(-0.020, -0.020, 0.030);
  leftPupil.add(leftGlint2);

  const leftGlint3 = new THREE.Mesh(glintMicroGeo, glintMat);
  leftGlint3.position.set(-0.012, 0.022, 0.034);
  leftPupil.add(leftGlint3);

  leftEyeGroup.add(leftPupil);
  group.add(leftEyeGroup);

  // Right Eye Assembly
  const rightEyeGroup = new THREE.Group();
  rightEyeGroup.position.set(0.25, 0.08, 0.71);
  rightEyeGroup.rotation.y = 0.10;

  const rightWhite = new THREE.Mesh(eyeWhiteGeo.clone(), eyeWhiteMat);
  rightEyeGroup.add(rightWhite);

  const rightEyelid = new THREE.Mesh(eyelidGeo.clone(), eyelidMat);
  rightEyelid.position.set(0, 0.03, 0.045);
  rightEyelid.rotation.set(-0.20, 0, 0);
  rightEyeGroup.add(rightEyelid);

  const rightPupil = new THREE.Mesh(pupilGeo.clone(), pupilMat);
  rightPupil.position.set(0, 0, 0.075);

  const rightIris = new THREE.Mesh(irisGeo.clone(), irisMat);
  rightIris.position.set(0, 0, -0.012);
  rightPupil.add(rightIris);

  const rightGlint1 = new THREE.Mesh(glintGeo.clone(), glintMat);
  rightGlint1.position.set(0.026, 0.026, 0.036);
  rightPupil.add(rightGlint1);

  const rightGlint2 = new THREE.Mesh(glintSmallGeo.clone(), glintMat);
  rightGlint2.position.set(-0.020, -0.020, 0.030);
  rightPupil.add(rightGlint2);

  const rightGlint3 = new THREE.Mesh(glintMicroGeo.clone(), glintMat);
  rightGlint3.position.set(-0.012, 0.022, 0.034);
  rightPupil.add(rightGlint3);

  rightEyeGroup.add(rightPupil);
  group.add(rightEyeGroup);

  // 4. Expressive Animated Eyebrows
  const browMat = new THREE.MeshStandardMaterial({
    color: 0x3d2011,
    roughness: 0.65,
  });

  const leftBrowGeo = createEyebrowGeometry(true);
  const leftEyebrow = new THREE.Mesh(leftBrowGeo, browMat);
  leftEyebrow.position.set(-0.25, 0.25, 0.69);
  leftEyebrow.rotation.set(0.10, -0.15, 0.05);
  group.add(leftEyebrow);

  const rightBrowGeo = createEyebrowGeometry(false);
  const rightEyebrow = new THREE.Mesh(rightBrowGeo, browMat);
  rightEyebrow.position.set(0.25, 0.25, 0.69);
  rightEyebrow.rotation.set(0.10, 0.15, -0.05);
  group.add(rightEyebrow);

  // 5. Cute Blushing Cheeks - Soft peach dimensional curved ellipsoid caps
  const blushMat = new THREE.MeshBasicMaterial({
    color: 0xf58778,
    transparent: true,
    opacity: 0.55,
    depthWrite: false,
  });
  const blushGeo = new THREE.SphereGeometry(0.095, 20, 14);
  blushGeo.scale(1.0, 0.65, 0.22); // Conforms to cheek curvature without knife-edge clipping

  const leftBlush = new THREE.Mesh(blushGeo, blushMat);
  leftBlush.position.set(-0.35, -0.05, 0.66);
  leftBlush.rotation.set(0.08, -0.38, -0.12);
  group.add(leftBlush);

  const rightBlush = new THREE.Mesh(blushGeo.clone(), blushMat);
  rightBlush.position.set(0.35, -0.05, 0.66);
  rightBlush.rotation.set(0.08, 0.38, 0.12);
  group.add(rightBlush);

  // 6. Cute Tiny Stubby Potato Arms / Paws
  const armGeo = new THREE.SphereGeometry(0.12, 18, 14);
  armGeo.scale(0.92, 1.35, 0.95);
  armGeo.translate(0, -0.09, 0.06); // Offset so shoulder pivot is at group origin

  const armMat = new THREE.MeshStandardMaterial({
    color: new THREE.Color('#d49b60'),
    roughness: 0.74,
    metalness: 0.02,
  });

  const leftArm = new THREE.Group();
  leftArm.position.set(-0.60, -0.16, 0.44);
  const leftArmMesh = new THREE.Mesh(armGeo, armMat);
  leftArm.add(leftArmMesh);
  leftArm.rotation.set(0.35, 0.40, 0.42);
  group.add(leftArm);

  const rightArm = new THREE.Group();
  rightArm.position.set(0.60, -0.16, 0.44);
  const rightArmMesh = new THREE.Mesh(armGeo.clone(), armMat);
  rightArm.add(rightArmMesh);
  rightArm.rotation.set(0.35, -0.40, -0.42);
  group.add(rightArm);

  // 7. Procedural Mouth Ribbon with Viseme Morph Targets
  const segments = 16;
  const mouthGeo = new THREE.BufferGeometry();
  const restPositions = generateMouthPositions('rest');
  mouthGeo.setAttribute('position', new THREE.BufferAttribute(restPositions, 3));

  // Construct ribbon indices (quads across segments)
  const indices: number[] = [];
  for (let i = 0; i < segments; i++) {
    const top1 = i * 2;
    const bot1 = i * 2 + 1;
    const top2 = (i + 1) * 2;
    const bot2 = (i + 1) * 2 + 1;
    indices.push(top1, bot1, top2);
    indices.push(bot1, bot2, top2);
  }
  mouthGeo.setIndex(indices);

  // Morph targets: happy, open, pursed, smirk
  mouthGeo.morphAttributes.position = [
    new THREE.BufferAttribute(generateMouthPositions('happy'), 3),
    new THREE.BufferAttribute(generateMouthPositions('open'), 3),
    new THREE.BufferAttribute(generateMouthPositions('pursed'), 3),
    new THREE.BufferAttribute(generateMouthPositions('smirk'), 3),
  ];
  mouthGeo.computeVertexNormals();

  const mouthMat = new THREE.MeshStandardMaterial({
    color: 0x4a2a16, // Warm dark brown mouth line
    roughness: 0.5,
    side: THREE.DoubleSide,
  });

  const mouthMesh = new THREE.Mesh(mouthGeo, mouthMat);
  mouthMesh.morphTargetDictionary = {
    happy: 0,
    open: 1,
    pursed: 2,
    smirk: 3,
  };
  mouthMesh.morphTargetInfluences = [0, 0, 0, 0];
  group.add(mouthMesh);

  // Viseme mapping controller
  const setViseme = (name: VisemeName, influence: number) => {
    if (!mouthMesh.morphTargetInfluences) return;
    const clamped = Math.max(0, Math.min(1, influence));
    if (name === 'rest') {
      // Rest smile corresponds to base positions (all morph influences 0)
      for (let i = 0; i < mouthMesh.morphTargetInfluences.length; i++) {
        mouthMesh.morphTargetInfluences[i] = 0;
      }
      return;
    }
    const idx = mouthMesh.morphTargetDictionary?.[name];
    if (idx !== undefined) {
      mouthMesh.morphTargetInfluences[idx] = clamped;
    }
  };

  const resetVisemes = () => {
    if (!mouthMesh.morphTargetInfluences) return;
    for (let i = 0; i < mouthMesh.morphTargetInfluences.length; i++) {
      mouthMesh.morphTargetInfluences[i] = 0;
    }
  };

  // Blinking: scale eye groups Y from 1.0 (open) down to 0.05 (closed)
  const setBlink = (blinkFactor: number) => {
    const clamped = Math.max(0, Math.min(1, blinkFactor));
    const scaleY = Math.max(0.05, 1.0 - clamped * 0.95);
    leftEyeGroup.scale.y = scaleY;
    rightEyeGroup.scale.y = scaleY;
  };

  // Gaze: offset pupils smoothly (-1 to 1)
  const setGaze = (x: number, y: number) => {
    const maxOffset = 0.05;
    const ox = Math.max(-1, Math.min(1, x)) * maxOffset;
    const oy = Math.max(-1, Math.min(1, y)) * maxOffset;
    leftPupil.position.x = ox;
    leftPupil.position.y = oy;
    rightPupil.position.x = ox;
    rightPupil.position.y = oy;
  };

  // Eyebrow expressions transform
  const setEyebrows = (expression: string) => {
    switch (expression) {
      case 'happy':
      case 'amused':
      case 'excited': {
        // Curved upwards gently, raised outer edges
        leftEyebrow.position.y = 0.275;
        leftEyebrow.rotation.z = 0.16;
        rightEyebrow.position.y = 0.275;
        rightEyebrow.rotation.z = -0.16;
        break;
      }
      case 'thinking':
      case 'thoughtful':
      case 'confused': {
        // Asymmetric: left raised inquisitively, right slightly furrowed
        leftEyebrow.position.y = 0.295;
        leftEyebrow.rotation.z = 0.26;
        rightEyebrow.position.y = 0.235;
        rightEyebrow.rotation.z = 0.14;
        break;
      }
      case 'surprised': {
        // Raised high both sides
        leftEyebrow.position.y = 0.315;
        leftEyebrow.rotation.z = 0.08;
        rightEyebrow.position.y = 0.315;
        rightEyebrow.rotation.z = -0.08;
        break;
      }
      case 'rest':
      case 'idle':
      case 'neutral':
      default: {
        // Gentle cute resting brow
        leftEyebrow.position.y = 0.25;
        leftEyebrow.rotation.z = 0.05;
        rightEyebrow.position.y = 0.25;
        rightEyebrow.rotation.z = -0.05;
        break;
      }
    }
  };

  // Stubby arm gestures
  const setArmGesture = (gesture: 'rest' | 'talking' | 'wave' | 'idle', t: number) => {
    if (gesture === 'talking') {
      // Lively talking gesture cadence
      const bob1 = Math.sin(t * 9) * 0.14;
      const bob2 = Math.cos(t * 7.5) * 0.12;
      leftArm.rotation.z = 0.45 + bob1;
      leftArm.rotation.x = 0.35 + bob2 * 0.8;
      rightArm.rotation.z = -0.45 - Math.sin(t * 9 + 1.2) * 0.14;
      rightArm.rotation.x = 0.35 + Math.cos(t * 7.5 + 1.2) * 0.10;
    } else if (gesture === 'wave') {
      leftArm.rotation.z = 0.45;
      leftArm.rotation.x = 0.35;
      rightArm.rotation.z = -1.1 + Math.sin(t * 12) * 0.35;
      rightArm.rotation.x = 0.2 + Math.cos(t * 12) * 0.15;
    } else {
      // Gentle resting breath sway
      const breath = Math.sin(t * 2) * 0.03;
      leftArm.rotation.z = 0.45 + breath;
      leftArm.rotation.x = 0.35;
      rightArm.rotation.z = -0.45 - breath;
      rightArm.rotation.x = 0.35;
    }
  };

  // Sprout springiness simulation
  let sproutAngleZ = 0;
  let sproutAngleX = 0;
  let sproutVelZ = 0;
  let sproutVelX = 0;
  let sproutTimer = 0;

  const updateSprout = (dt: number, externalTiltZ = 0) => {
    const clampedDt = Math.max(0.001, Math.min(0.05, dt));
    sproutTimer += clampedDt;

    // Secondary inertia: sprout lags behind body tilt
    const targetAngleZ = -externalTiltZ * 0.35;
    const stiffness = 85;
    const damping = 9;

    const accelZ = -stiffness * (sproutAngleZ - targetAngleZ) - damping * sproutVelZ;
    sproutVelZ += accelZ * clampedDt;
    sproutAngleZ += sproutVelZ * clampedDt;

    // Gentle ambient flutter
    const ambientFlutterX = Math.sin(sproutTimer * 3.2) * 0.03;
    const accelX = -stiffness * (sproutAngleX - ambientFlutterX) - damping * sproutVelX;
    sproutVelX += accelX * clampedDt;
    sproutAngleX += sproutVelX * clampedDt;

    sproutGroup.rotation.z = sproutAngleZ;
    sproutGroup.rotation.x = sproutAngleX;
  };

  // Duplex Conversational Reactions (Backchannel Nod & Instant Barge-In Surprise)
  let nodTimer = 0;
  let nodTotalDuration = 0.4; // default ~400ms

  let bargeInTimer = 0;
  let bargeInTotalDuration = 0.5; // default ~500ms

  /**
   * Gentle head pitch nod (pitch rotation forward and back over ~400ms)
   * for backchannel feedback ("uh-huh") without disrupting mouth animation.
   */
  const nod = (durationMs = 400) => {
    nodTotalDuration = Math.max(0.05, durationMs / 1000);
    nodTimer = nodTotalDuration;
  };

  /**
   * Instant surprised micro-reaction for barge-in:
   * Eyebrows lift high, mouth immediately snaps from talking viseme to rest,
   * and head gives a slight inquisitive tilt.
   */
  const reactBargeIn = (durationMs = 500) => {
    bargeInTotalDuration = Math.max(0.05, durationMs / 1000);
    bargeInTimer = bargeInTotalDuration;
    // Snap mouth shut immediately to resting viseme
    resetVisemes();
    setViseme('rest', 1.0);
    setEyebrows('surprised');
  };

  /**
   * Update reaction physics and offsets each frame.
   */
  const updateReactions = (dt: number) => {
    const clampedDt = Math.max(0, Math.min(1.0, dt));

    let nodPitchX = 0;
    if (nodTimer > 0) {
      nodTimer = Math.max(0, nodTimer - clampedDt);
      if (nodTimer > 0) {
        const progress = 1 - (nodTimer / nodTotalDuration);
        // Forward and back head pitch curve: bows gently forward then returns smoothly
        nodPitchX = Math.sin(progress * Math.PI) * 0.16;
      }
    }

    let bargeInTiltZ = 0;
    let bargeInActive = false;
    if (bargeInTimer > 0) {
      bargeInTimer = Math.max(0, bargeInTimer - clampedDt);
      if (bargeInTimer > 0) {
        const progress = 1 - (bargeInTimer / bargeInTotalDuration);
        // Inquisitive head tilt smoothly decaying
        const factor = Math.sin((1 - progress) * Math.PI * 0.5);
        bargeInTiltZ = factor * 0.12;
        bargeInActive = true;
      }
    }

    return {
      nodPitchX,
      bargeInTiltZ,
      bargeInActive,
    };
  };

  // Cleanup helper
  const dispose = () => {
    bodyGeo.dispose();
    bodyMat.dispose();
    if (bumpTex) bumpTex.dispose();

    stemGeo.dispose();
    stemMat.dispose();
    leftLeafGeo.dispose();
    rightLeafGeo.dispose();
    leafMat.dispose();

    eyeWhiteGeo.dispose();
    eyeWhiteMat.dispose();
    irisGeo.dispose();
    irisMat.dispose();
    pupilGeo.dispose();
    pupilMat.dispose();
    eyelidGeo.dispose();
    eyelidMat.dispose();
    glintGeo.dispose();
    glintSmallGeo.dispose();
    glintMicroGeo.dispose();
    glintMat.dispose();

    leftBrowGeo.dispose();
    rightBrowGeo.dispose();
    browMat.dispose();

    blushGeo.dispose();
    blushMat.dispose();

    armGeo.dispose();
    armMat.dispose();

    mouthGeo.dispose();
    mouthMat.dispose();
  };

  return {
    group,
    bodyMesh,
    leftEyeGroup,
    rightEyeGroup,
    leftPupil,
    rightPupil,
    mouthMesh,
    sproutGroup,
    leftEyebrow,
    rightEyebrow,
    leftArm,
    rightArm,
    setViseme,
    resetVisemes,
    setBlink,
    setGaze,
    setEyebrows,
    setArmGesture,
    updateSprout,
    nod,
    reactBargeIn,
    updateReactions,
    dispose,
  };
}
