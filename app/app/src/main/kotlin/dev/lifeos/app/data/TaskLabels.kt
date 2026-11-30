package dev.lifeos.app.data

import java.text.Normalizer
import java.time.LocalDate

/**
 * Labels of tasks and the order of the tasks screen (#213). A task's label is its course or
 * its project; the screen shows Today on top (overdue first, from every label), then one row
 * per label, then Upcoming: this week (every task due in the next seven days, with its
 * label), and the tasks without a label that are due later or have no date.
 */
object TaskLabels {
    const val MAX_NAME = 60

    /** How far "this week" reaches: the seven days after today. */
    const val WEEK_DAYS = 7L

    /** A label's row: its tasks by date (those without one last) and its nearest due date. */
    data class Group(val key: String, val name: String, val tasks: List<Task>, val nearest: LocalDate?)

    data class Layout(
        val today: List<Task>,
        val groups: List<Group>,
        val week: List<Task>,
        val later: List<Task>,
        val noDate: List<Task>,
    ) {
        val empty: Boolean get() = today.isEmpty() && groups.isEmpty() && week.isEmpty() && later.isEmpty() && noDate.isEmpty()
    }

    /**
     * The id the computer stores a label's name under (the bridge's `label_id`): lower-case
     * ASCII words joined by "-". Null when the name holds no letter or digit.
     */
    fun id(name: String): String? {
        val turkish = mapOf('ı' to 'i', 'İ' to 'I', 'ğ' to 'g', 'Ğ' to 'G', 'ş' to 's', 'Ş' to 'S', 'ç' to 'c', 'Ç' to 'C', 'ö' to 'o', 'Ö' to 'O', 'ü' to 'u', 'Ü' to 'U')
        val plain = Normalizer.normalize(name.map { turkish[it] ?: it }.joinToString(""), Normalizer.Form.NFKD)
            .filter { Character.getType(it) != Character.NON_SPACING_MARK.toInt() }
            .lowercase(java.util.Locale.ROOT)
        return plain.replace(Regex("[^a-z0-9]+"), "-").trim('-').take(80).trimEnd('-').ifEmpty { null }
    }

    /** What the owner may type as a label's name: one line without the marks the task file uses. */
    fun typed(text: String): String = text.replace("\n", " ").filterNot { it in "()|^" }.take(MAX_NAME)

    /** The key of a task's label ("c:" a course, "p:" a project), or null without one. */
    fun keyOf(task: Task): String? =
        task.course?.takeIf { it.isNotBlank() }?.let { "c:$it" } ?: task.project?.takeIf { it.isNotBlank() }?.let { "p:$it" }

    /** The name to show for a project label: the owner's, else its id as words. */
    fun projectName(id: String, names: Map<String, String>): String =
        names[id] ?: id.replace('-', ' ').replaceFirstChar { it.uppercase() }

    /** Names of the project labels: the computer's, and those of writes still waiting on this phone. */
    fun names(server: List<TaskLabel>, outbox: List<OutboxItem>): Map<String, String> {
        val waiting = outbox.mapNotNull { item -> item.label?.takeIf { it.isNotBlank() }?.let { name -> id(name)?.let { it to name } } }
        return waiting.toMap() + server.associate { it.id to it.name }
    }

    /** By date, tasks without one last; otherwise as given. */
    fun byDate(tasks: List<Task>): List<Task> {
        val (dated, undated) = tasks.partition { Dates.parse(it.due) != null }
        return dated.sortedBy { Dates.parse(it.due) } + undated
    }

    fun layout(open: List<Task>, today: LocalDate, nameOf: (Task) -> String?): Layout {
        val weekEnd = today.plusDays(WEEK_DAYS)
        fun day(task: Task) = Dates.parse(task.due)
        val now = open.filter { task -> day(task)?.let { it <= today } == true }.sortedBy { day(it) }
        val week = open.filter { task -> day(task)?.let { it > today && it <= weekEnd } == true }.sortedBy { day(it) }
        val groups = open.filter { keyOf(it) != null }.groupBy { keyOf(it)!! }.map { (key, tasks) ->
            val sorted = byDate(tasks)
            Group(key, nameOf(tasks.first()) ?: key.drop(2), sorted, sorted.firstNotNullOfOrNull { day(it) })
        }.sortedWith(compareBy<Group, LocalDate?>(nullsLast()) { it.nearest }.thenBy { it.name.lowercase() })
        val plain = open.filter { keyOf(it) == null }
        return Layout(
            today = now,
            groups = groups,
            week = week,
            later = plain.filter { task -> day(task)?.let { it > weekEnd } == true }.sortedBy { day(it) },
            noDate = plain.filter { day(it) == null },
        )
    }
}
