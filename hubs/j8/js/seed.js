// For replays only: fills a new log with what the recorded channel found in its own: `rows` is a list of {table, rows}
// (the tables' rows as they were), `sequence` the last id each table had given out.
export function seed(db, rows, sequence) {
  for (const { table, rows: list } of rows) {
    for (const row of list) db.sql(`INSERT INTO ${table} VALUES (${row.map(() => '?').join(', ')})`, row);
  }
  for (const [table, seq] of Object.entries(sequence)) {
    db.sql('DELETE FROM sqlite_sequence WHERE name = ?', [table]);
    db.sql('INSERT INTO sqlite_sequence (name, seq) VALUES (?, ?)', [table, seq]);
  }
}
