//! Ready jobs are ranked by remaining critical-path cost. A failure stops new
//! admissions. Every outstanding child is joined before any workspace is reused.
use super::*;
use std::{collections::BinaryHeap, sync::mpsc};
pub struct Task<'a> {
    action: Box<dyn Fn() -> Result<()> + Send + Sync + 'a>,
    needs: Vec<String>,
    weight: u64,
}
pub type Tasks<'a> = Map<Task<'a>>;
impl<'a> Task<'a> {
    pub fn new<F: Fn() -> Result<()> + Sync + Send + 'a>(
        needs: Vec<String>,
        weight: u64,
        action: F,
    ) -> Self {
        Self {
            action: Box::new(action),
            needs,
            weight,
        }
    }
}
pub fn schedule(tasks: &Tasks, width: usize) -> Result<()> {
    if tasks.is_empty() {
        return Ok(());
    }
    let names: Vec<_> = tasks.keys().map(String::as_str).collect();
    let actions: Vec<_> = tasks.values().collect();
    let count = names.len();
    let mut waiting = vec![0; count];
    let mut users = vec![vec![]; count];
    let mut inputs = vec![vec![]; count];
    for (i, task) in actions.iter().enumerate() {
        for n in &task.needs {
            let j = names
                .binary_search(&n.as_str())
                .map_err(|_| format!("Missing job {n}"))?;
            inputs[i].push(j);
            users[j].push(i);
            waiting[i] += 1;
        }
    }
    let mut weights: Vec<_> = actions.iter().map(|t| t.weight).collect();
    let mut visited = 0;
    let mut remaining: Vec<_> = users.iter().map(Vec::len).collect();
    let mut pending: Vec<_> = (0..count).filter(|&i| remaining[i] == 0).collect();
    while let Some(i) = pending.pop() {
        visited += 1;
        for &j in &inputs[i] {
            weights[j] = weights[j].max(actions[j].weight.saturating_add(weights[i]));
            remaining[j] -= 1;
            if remaining[j] == 0 {
                pending.push(j)
            }
        }
    }
    require!(visited == count, "Build graph has a cycle");
    let mut ready: BinaryHeap<_> = (0..count)
        .filter(|&i| waiting[i] == 0)
        .map(|i| (weights[i], i))
        .collect();
    let pool = rayon::ThreadPoolBuilder::new()
        .num_threads(width.min(count))
        .build()?;
    let (tx, rx) = mpsc::channel();
    pool.in_place_scope(move |scope| -> Result<()> {
        let mut running = 0;
        for _ in 0..count {
            while running < width {
                let Some((_, i)) = ready.pop() else { break };
                running += 1;
                let task = actions[i];
                let reply = tx.clone();
                scope.spawn(move |_| {
                    let result =
                        std::panic::catch_unwind(std::panic::AssertUnwindSafe(&task.action))
                            .unwrap_or_else(|_| Err("Build action aborted".into()));
                    let _ = reply.send((i, result));
                });
            }
            require!(running > 0, "No ready build action");
            let (i, done) = rx.recv()?;
            done?;
            running -= 1;
            for &j in &users[i] {
                waiting[j] -= 1;
                if waiting[j] == 0 {
                    ready.push((weights[j], j))
                }
            }
        }
        Ok(())
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::Mutex;
    #[test]
    fn chain_beats_leaf() {
        let order = Mutex::new(Vec::new());
        let mut jobs = Tasks::new();
        for (key, weight, prev) in [("a", 2, vec![]), ("b", 1, vec![]), ("c", 10, args!["b"])] {
            let output = &order;
            jobs.insert(
                key.into(),
                Task::new(prev, weight, move || {
                    output.lock().unwrap().push(key);
                    Ok(())
                }),
            );
        }
        schedule(&jobs, 1).unwrap();
        assert_eq!(*order.lock().unwrap(), vec!["b", "c", "a"]);
    }
    #[test]
    fn invalid_graph_never_starts() {
        for dep in ["missing", "x"] {
            let mut jobs = Tasks::new();
            jobs.insert(
                "x".into(),
                Task::new(args![dep], 1, || panic!("Must not run")),
            );
            assert!(schedule(&jobs, 2).is_err());
        }
    }
}
