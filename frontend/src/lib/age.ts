/** Completed years between a ``YYYY-MM-DD`` birth date and a given day. */
export function ageOn(birthDate: string, day: Date): number {
  const [year, month, date] = birthDate.split("-").map(Number);
  const beforeBirthday =
    day.getMonth() + 1 < month || (day.getMonth() + 1 === month && day.getDate() < date);
  return Math.max(0, day.getFullYear() - year - (beforeBirthday ? 1 : 0));
}
