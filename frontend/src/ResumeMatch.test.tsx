import { render, screen } from "@testing-library/react";
import ResumeMatch from "./ResumeMatch";

it("distinguishes omissions and unknowns from supported keywords", () => {
  render(<ResumeMatch rows={[
    {category:"Required", requirement:"Build APIs", profile:"Built APIs", resume:"Created APIs", status:"Covered"},
    {category:"Preferred", requirement:"Mentorship", profile:"Mentored peers", resume:"", status:"Omitted"},
    {category:"Keyword", requirement:"Java", profile:"", resume:"Java", status:"Review"},
    {category:"Keyword", requirement:"SQL", profile:"SQL", resume:"Used SQL", status:"Covered"},
  ]} />);
  expect(screen.getByText("Supported keywords 1 / 1")).toBeInTheDocument();
  expect(screen.getByText("Required 1 / 1")).toBeInTheDocument();
  expect(screen.getByText("Mentored peers")).toBeInTheDocument();
  expect(screen.getByText(/1 supported but omitted.*1 to review/)).toBeInTheDocument();
});
