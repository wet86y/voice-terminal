import assert from 'node:assert/strict'
import test from 'node:test'
import { imagePointToScreen, mapImageArguments } from '../../../../../.local/build/dsh/bundles/voice-terminal-test/lib/device-control/coordinates.js'

const mapping = { attachmentId: 'reference', contentRect: { x: 64, y: 40, width: 400, height: 300 },
  screenRect: { x: -1592, y: 205, width: 784, height: 592 } }

test('参考内容坐标映射包含缩放、负屏幕位置及捕获裁剪，不把留白加入落点', () => {
  assert.deepEqual(imagePointToScreen(mapping, 0, 0), { x: -1592, y: 205 })
  assert.deepEqual(imagePointToScreen(mapping, 100, 150), { x: -1396, y: 501 })
  assert.deepEqual(imagePointToScreen(mapping, 399, 299), { x: -809, y: 796 })
  const differentPadding = { ...mapping, contentRect: { ...mapping.contentRect, x: 96, y: 80 } }
  assert.deepEqual(imagePointToScreen(differentPadding, 100, 150), imagePointToScreen(mapping, 100, 150))
})

test('原生、缩小及放大参考图的每个边缘点都映射到真实区域内', () => {
  for (const [width, height, targetWidth, targetHeight] of [[800, 600, 800, 600], [400, 300, 800, 600],
    [800, 600, 400, 300], [533, 317, 1333, 793], [1, 1, 50, 75]]) {
    const current = { ...mapping, contentRect: { x: 64, y: 40, width, height },
      screenRect: { x: 2870, y: -800, width: targetWidth, height: targetHeight } }
    for (const [x, y] of [[0, 0], [width - 1, height - 1], [Math.floor(width / 2), Math.floor(height / 2)]]) {
      const point = imagePointToScreen(current, x, y)
      assert.ok(point.x >= 2870 && point.x < 2870 + targetWidth)
      assert.ok(point.y >= -800 && point.y < -800 + targetHeight)
    }
  }
})

test('越界、小数及非法模式明确拒绝，不钳制或猜测单位', () => {
  for (const point of [[-1, 0], [400, 0], [0, 300], [0, -1], [0.5, 20], [NaN, 1], ['12', 20]]) {
    assert.throws(() => imagePointToScreen(mapping, ...point), /范围内的整数/)
  }
  assert.throws(() => mapImageArguments('click', { x: 10, y: 20, coordinate_space: 'image_content' }), /没有可用/)
  assert.throws(() => mapImageArguments('click', { x: 10, y: 20, coordinate_space: 'canvas' }, mapping), /坐标模式/)
  assert.throws(() => mapImageArguments('click', { elementId: '1', coordinate_space: 'image_content' }, mapping), /不能混用/)
})

test('拖动起终点同图映射，旧屏幕坐标以及元素调用保持原值', () => {
  const point = { x: 100, y: 150 }
  assert.deepEqual(mapImageArguments('click', point, mapping), point)
  assert.deepEqual(mapImageArguments('click', { ...point, coordinate_space: 'screen' }, mapping), point)
  assert.deepEqual(mapImageArguments('click', { elementId: '1.2' }, mapping), { elementId: '1.2' })
  assert.deepEqual(mapImageArguments('move', { x: 0, y: 0, coordinate_space: 'image_content', drag: { toX: 399, toY: 299 } }, mapping),
    { x: -1592, y: 205, drag: { toX: -809, toY: 796 } })
  assert.throws(() => mapImageArguments('move', { ...point, coordinate_space: 'image_content', drag: { toX: 400, toY: 1 } }, mapping), /范围内/)
  assert.throws(() => mapImageArguments('move', { ...point, coordinate_space: 'image_content', drag: { toElementId: '1.2' } }, mapping), /同一参考图/)
})

test('批量中的图片与旧坐标分别转换，任何越界在派发前拒绝', () => {
  const args = { steps: [{ kind: 'click', x: 100, y: 150, coordinate_space: 'image_content' },
    { kind: 'click', x: -1500, y: 250 }, { kind: 'type', elementId: '1.2', text: '测试' }], continueOnError: false }
  assert.deepEqual(mapImageArguments('multi_action', args, mapping).steps, [
    { kind: 'click', x: -1396, y: 501 }, { kind: 'click', x: -1500, y: 250 }, { kind: 'type', elementId: '1.2', text: '测试' }])
  assert.throws(() => mapImageArguments('multi_action', { steps: [{ kind: 'click', x: 400, y: 0, coordinate_space: 'image_content' }] }, mapping), /范围内/)
})
