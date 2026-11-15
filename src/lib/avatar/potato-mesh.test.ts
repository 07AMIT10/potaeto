import { describe, it, expect } from 'vitest';
import { createPotatoAvatar } from './potato-mesh';

describe('potato-mesh', () => {
  it('creates potato avatar with all components and morph targets', () => {
    const avatar = createPotatoAvatar();

    expect(avatar.group).toBeDefined();
    expect(avatar.bodyMesh).toBeDefined();
    expect(avatar.leftEyeGroup).toBeDefined();
    expect(avatar.rightEyeGroup).toBeDefined();
    expect(avatar.mouthMesh).toBeDefined();

    // Check morph target dictionary
    expect(avatar.mouthMesh.morphTargetDictionary).toHaveProperty('happy');
    expect(avatar.mouthMesh.morphTargetDictionary).toHaveProperty('open');
    expect(avatar.mouthMesh.morphTargetDictionary).toHaveProperty('pursed');
    expect(avatar.mouthMesh.morphTargetDictionary).toHaveProperty('smirk');

    // Test setting viseme
    avatar.setViseme('happy', 0.8);
    const happyIdx = avatar.mouthMesh.morphTargetDictionary?.happy;
    expect(avatar.mouthMesh.morphTargetInfluences?.[happyIdx!]).toBeCloseTo(0.8);

    // Test blink
    avatar.setBlink(1.0);
    expect(avatar.leftEyeGroup.scale.y).toBeCloseTo(0.05);

    avatar.setBlink(0);
    expect(avatar.leftEyeGroup.scale.y).toBeCloseTo(1.0);

    // Test gaze
    avatar.setGaze(0.5, -0.5);
    expect(avatar.leftPupil.position.x).toBeGreaterThan(0);
    expect(avatar.leftPupil.position.y).toBeLessThan(0);

    // Cleanup
    avatar.dispose();
  });

  it('creates leafy sprout on head with secondary inertia sway', () => {
    const avatar = createPotatoAvatar();

    expect(avatar.sproutGroup).toBeDefined();
    expect(avatar.sproutGroup.children.length).toBeGreaterThanOrEqual(3); // stem + 2 leaves

    // Initial rotation
    const initRotZ = avatar.sproutGroup.rotation.z;

    // Simulate updateSprout with body tilt
    avatar.updateSprout(0.016, 0.2);
    expect(avatar.sproutGroup.rotation.z).not.toBe(initRotZ);

    avatar.dispose();
  });

  it('supports expressive animated eyebrows for happy, thinking, surprised, and rest', () => {
    const avatar = createPotatoAvatar();

    expect(avatar.leftEyebrow).toBeDefined();
    expect(avatar.rightEyebrow).toBeDefined();

    // Test rest
    avatar.setEyebrows('rest');
    const restLeftY = avatar.leftEyebrow.position.y;
    const restRightY = avatar.rightEyebrow.position.y;
    expect(restLeftY).toBeCloseTo(0.25);
    expect(restRightY).toBeCloseTo(0.25);

    // Test happy (curved upwards gently, lifted higher)
    avatar.setEyebrows('happy');
    expect(avatar.leftEyebrow.position.y).toBeGreaterThan(restLeftY);
    expect(avatar.rightEyebrow.position.y).toBeGreaterThan(restRightY);
    expect(avatar.leftEyebrow.rotation.z).toBeGreaterThan(0);
    expect(avatar.rightEyebrow.rotation.z).toBeLessThan(0);

    // Test thinking (asymmetric: left raised inquisitively, right slightly furrowed)
    avatar.setEyebrows('thinking');
    expect(avatar.leftEyebrow.position.y).toBeGreaterThan(restLeftY); // raised
    expect(avatar.rightEyebrow.position.y).toBeLessThan(restRightY); // furrowed lower
    expect(avatar.leftEyebrow.rotation.z).toBeGreaterThan(avatar.leftEyebrow.position.y * 0.5);

    // Test surprised (raised high both sides)
    avatar.setEyebrows('surprised');
    expect(avatar.leftEyebrow.position.y).toBeGreaterThan(0.30);
    expect(avatar.rightEyebrow.position.y).toBeGreaterThan(0.30);

    avatar.dispose();
  });

  it('creates rich Pixar-style eyes with sclera, upper eyelid, iris, pupil, and 3 glints', () => {
    const avatar = createPotatoAvatar();

    // Left eye group contains sclera, eyelid contour, and pupil
    expect(avatar.leftEyeGroup.children.length).toBeGreaterThanOrEqual(3);

    // Left pupil contains iris and 3 specular sparkle glints
    expect(avatar.leftPupil.children.length).toBeGreaterThanOrEqual(4);

    avatar.dispose();
  });

  it('creates stubby potato paws and animates gestures', () => {
    const avatar = createPotatoAvatar();

    expect(avatar.leftArm).toBeDefined();
    expect(avatar.rightArm).toBeDefined();

    // Test idle gesture
    avatar.setArmGesture('idle', 1.0);
    const idleLeftZ = avatar.leftArm.rotation.z;

    // Test talking gesture
    avatar.setArmGesture('talking', 1.0);
    expect(avatar.leftArm.rotation.z).not.toBe(idleLeftZ);

    avatar.dispose();
  });

  it('supports duplex conversational reactions: nod() and reactBargeIn()', () => {
    const avatar = createPotatoAvatar();

    expect(typeof avatar.nod).toBe('function');
    expect(typeof avatar.reactBargeIn).toBe('function');
    expect(typeof avatar.updateReactions).toBe('function');

    // 1. Initial reactions idle
    const initReactions = avatar.updateReactions(0.016);
    expect(initReactions.nodPitchX).toBe(0);
    expect(initReactions.bargeInTiltZ).toBe(0);
    expect(initReactions.bargeInActive).toBe(false);

    // 2. Trigger nod() for backchannel acknowledgment
    avatar.nod(400);
    // At midway progress (~200ms into nod)
    const midNod = avatar.updateReactions(0.2);
    expect(midNod.nodPitchX).toBeGreaterThan(0.1);
    expect(midNod.bargeInActive).toBe(false);

    // After nod duration expires, nod returns to 0
    const endNod = avatar.updateReactions(0.25);
    expect(endNod.nodPitchX).toBe(0);

    // 3. Trigger reactBargeIn() for instant surprise reaction
    // Set mouth to open viseme first
    avatar.setViseme('open', 0.9);
    expect(avatar.mouthMesh.morphTargetInfluences?.[avatar.mouthMesh.morphTargetDictionary!.open]).toBeCloseTo(0.9);

    avatar.reactBargeIn(500);

    // Immediate reaction: mouth snaps shut to rest (influences 0)
    for (let i = 0; i < avatar.mouthMesh.morphTargetInfluences!.length; i++) {
      expect(avatar.mouthMesh.morphTargetInfluences![i]).toBe(0);
    }
    // Eyebrows shoot high to surprised position (>0.30)
    expect(avatar.leftEyebrow.position.y).toBeGreaterThan(0.30);
    expect(avatar.rightEyebrow.position.y).toBeGreaterThan(0.30);

    // Inquisitive tilt is active
    const bargeInReaction = avatar.updateReactions(0.1);
    expect(bargeInReaction.bargeInActive).toBe(true);
    expect(bargeInReaction.bargeInTiltZ).toBeGreaterThan(0.05);

    // After duration completes
    avatar.updateReactions(0.45);
    const postBargeIn = avatar.updateReactions(0.05);
    expect(postBargeIn.bargeInActive).toBe(false);
    expect(postBargeIn.bargeInTiltZ).toBe(0);

    avatar.dispose();
  });
});
