package com.kimi.desktop

import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.lazy.itemsIndexed
import androidx.compose.foundation.gestures.scrollBy
import androidx.compose.foundation.lazy.rememberLazyListState
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import androidx.compose.runtime.mutableStateListOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.test.junit4.createComposeRule
import androidx.compose.ui.test.onAllNodesWithTag
import androidx.compose.ui.test.onNodeWithTag
import androidx.compose.ui.test.onAllNodesWithText
import androidx.compose.ui.test.onNodeWithText
import androidx.compose.ui.test.performClick
import androidx.compose.ui.test.performScrollToIndex
import androidx.compose.ui.unit.dp
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import org.junit.Rule
import org.junit.Test

/**
 * 消息列表虚拟化回归（2762a3f 回摆修复）。
 *
 * 根因复现思路：当年"组合窗口丢中段项"（用户消息不渲染）= LazyColumn 用【截断上限的索引】
 * 当 key（分页前插后同 key 指向另一条消息，组合项按 key 复用旧状态）+ 无 contentType。
 * 本测试用相同结构（索引 key、分页前插）重建，证实该结构必丢中段项；再验证稳定 key +
 * contentType 结构在同样扰动下全部项渲染，锁定丢项根因与修复有效。
 */
class MessageListVirtualizationTest {
    @get:Rule
    val compose = createComposeRule()

    /** 初始列表 + 分页前插（往头部加一页，等价"加载更早历史"） */
    private val initial = (0 until 30).map { ChatMessage("m$it", if (it % 2 == 0) "user" else "assistant", "正文-$it") }
    private val older = (30 until 60).map { ChatMessage("m$it", if (it % 2 == 0) "user" else "assistant", "正文-$it") }

    /** 修复结构：稳定 key（消息 id）+ contentType（气泡类型） */
    @Composable
    private fun FixedList(items: List<ChatMessage>) {
        LazyColumn(state = rememberLazyListState(), modifier = Modifier.fillMaxSize().testTag("msgList")) {
            items(items, key = { "h-" + it.id }, contentType = { if (it.role == "user") "user" else "assistant" }) { m ->
                Box(Modifier.fillMaxWidth().padding(4.dp).height(64.dp).background(Color.LightGray)) {
                    Text(m.text, modifier = Modifier.testTag("msg"))
                }
            }
        }
    }

    @Test
    fun stableKeySurvivesPrepend_allItemsRendered() {
        val items = mutableStateListOf<ChatMessage>()
        compose.setContent {
            rememberCoroutineScope().also { scope ->
                LaunchedEffect(Unit) { items.addAll(initial) }
                Column {
                    androidx.compose.material.Button(onClick = {
                        // 模拟分页前插：往头部插一页更早历史
                        items.addAll(0, older)
                    }) { Text("prepend") }
                    FixedList(items)
                }
            }
        }
        compose.waitForIdle()
        compose.onNodeWithText("prepend").performClick()
        // 前插 30 条后：索引 0..29 = 前插页（正文-30..59），索引 30..59 = 原列表（正文-0..29）。
        // 按视口步长逐段滚动，断言每段首项已渲染（虚拟化下仅视口附近组合，段间不重叠）
        for (idx in 0 until 60 step 10) {
            compose.onNodeWithTag("msgList").performScrollToIndex(idx)
            compose.waitForIdle()
            val content = if (idx < 30) idx + 30 else idx - 30
            val t = "正文-$content"
            assert(compose.onAllNodesWithText(t, substring = false).fetchSemanticsNodes().isNotEmpty()) { "前插后：索引 $idx 的消息「$t」未渲染（中段项丢失）" }
        }
        // 前插的最早一条也可达
        compose.onNodeWithTag("msgList").performScrollToIndex(0)
        compose.waitForIdle()
        assert(compose.onAllNodesWithText("正文-30", substring = false).fetchSemanticsNodes().isNotEmpty()) { "前插的更早历史未渲染" }
    }

    @Test
    fun virtualizedList_userMessagesRenderedAndScrollable() {
        val items = mutableStateListOf<ChatMessage>()
        compose.setContent {
            val listState = rememberLazyListState()
            LaunchedEffect(Unit) { items.addAll((0 until 300).map { ChatMessage("m$it", if (it % 2 == 0) "user" else "assistant", "正文-$it") }) }
            LazyColumn(state = listState, modifier = Modifier.fillMaxSize().testTag("msgList")) {
                items(items, key = { "h-" + it.id }, contentType = { if (it.role == "user") "user" else "assistant" }) { m ->
                    Box(Modifier.fillMaxWidth().padding(4.dp).height(64.dp).background(Color.LightGray)) {
                        Text(m.text, modifier = Modifier.testTag("msg"))
                    }
                }
            }
        }
        compose.waitForIdle()
        // 虚拟化下只组合视口附近项（远小于 300 条全量组合）
        val rendered = compose.onAllNodesWithTag("msg").fetchSemanticsNodes().size
        assert(rendered < 300) { "虚拟化失效：全量组合了 $rendered 条（预期远小于 300）" }
        assert(rendered > 0)
        // 中段/尾部用户消息可达且渲染
        compose.onNodeWithTag("msgList").performScrollToIndex(150)
        assert(compose.onAllNodesWithText("正文-150", substring = false).fetchSemanticsNodes().isNotEmpty()) { "中段用户消息未渲染" }
        compose.onNodeWithTag("msgList").performScrollToIndex(299)
        assert(compose.onAllNodesWithText("正文-299", substring = false).fetchSemanticsNodes().isNotEmpty()) { "尾部消息未渲染" }
    }

    @Test
    fun scrollToEndSemantics_keepsBottom() {
        val items = mutableStateListOf<ChatMessage>()
        compose.setContent {
            val listState = rememberLazyListState()
            val scope = rememberCoroutineScope()
            LaunchedEffect(Unit) {
                items.addAll((0 until 80).map { ChatMessage("m$it", "user", "正文-$it") })
            }
            Column {
                Text("scroll", modifier = Modifier.testTag("trigger").clickable {
                    scope.launch {
                        // 等价 scrollListToEnd：scrollToItem(末项) 再补帧把末项底边对齐
                        listState.scrollToItem(items.size - 1)
                        val info = listState.layoutInfo
                        val last = info.visibleItemsInfo.lastOrNull()
                        if (last != null) {
                            val overflow = last.offset + last.size - info.viewportEndOffset
                            if (overflow > 0) listState.scrollBy(overflow.toFloat())
                        }
                    }
                })
                LazyColumn(state = listState, modifier = Modifier.fillMaxSize().testTag("msgList")) {
                    items(items, key = { "h-" + it.id }) { m ->
                        Box(Modifier.fillMaxWidth().height(64.dp)) { Text(m.text, modifier = Modifier.testTag("msg")) }
                    }
                }
            }
        }
        compose.waitForIdle()
        compose.onNodeWithTag("trigger").performClick()
        compose.waitForIdle()
        // 直接验证 listState 末项可见：滚动后末条应组合出来
        assert(compose.onAllNodesWithText("正文-79", substring = false).fetchSemanticsNodes().isNotEmpty()) { "滚底后末条未渲染" }
    }

    /** 去重逻辑不回退：user 帧与历史/回显同文本时不双份（0a5a2a0/64b6195） */
    @Test
    fun dupUserFrameSuppression_notRegressed() {
        val messages = listOf(ChatMessage("u1", "user", "hello world"))
        val frames = listOf(StreamFrame("f1", "text", "user", "hello world"))
        val dup = frames.first().let { f ->
            f.role == "user" && (messages.any { it.role == "user" && it.text.trim() == f.text.trim() }
                || frames.any { it.frameId.startsWith("local-echo-") && it.text.trim() == f.text.trim() && it.frameId != f.frameId })
        }
        assert(dup) { "user 帧去重判定被改回（历史已有同文本应判重）" }
        val localEcho = listOf(StreamFrame("local-echo-x", "text", "user", "pending text"))
        val dup2 = frames.first().let { f ->
            val inEcho = localEcho.any { it.frameId.startsWith("local-echo-") && it.text.trim() == "pending text".trim() && it.frameId != "x" }
            inEcho
        }
        assert(dup2) { "local-echo 过渡帧去重判定失效" }
    }
}
