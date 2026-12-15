import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { LocalMatches, LibraryScreen } from "./Library";
import { request } from "./api";

vi.mock("./api", () => ({
  request: vi.fn(),
  jsonInit: (method:string, body:unknown) => ({method,body:JSON.stringify(body)}),
}));
vi.mock("./person", () => ({usePerson:()=>({person:{id:4}})}));

beforeEach(()=>vi.resetAllMocks());

it("shows evidence and waits for an explicit reuse click",async()=>{
  const reload = vi.fn();
  vi.mocked(request).mockResolvedValueOnce({matches:[{
    id:9, name:"Backend", version:3, score:96, advice:"Reuse existing resume",
    rows:[{category:"Responsibility",requirement:"Build APIs",status:"Covered",resume:"Built APIs",profile:"Built Python APIs"}]
  }]}).mockResolvedValueOnce({});
  render(<MemoryRouter><LocalMatches id={5} reload={reload}/></MemoryRouter>);
  expect(await screen.findByText("Reuse existing resume")).toBeInTheDocument();
  expect(screen.getByText("Built Python APIs")).toBeInTheDocument();
  expect(request).toHaveBeenCalledTimes(1);
  fireEvent.click(screen.getByText(/Use this resume/));
  await waitFor(()=>expect(reload).toHaveBeenCalled());
  expect(request).toHaveBeenLastCalledWith("/applications/5/reuse/9",{method:"POST"});
});

it("keeps stale entries out of matching until explicitly approved",async()=>{
  vi.mocked(request).mockResolvedValue({suggestions:[],sources:[],entries:[{
    id:7,name:"Applied AI",source_id:11,stale:true,version:2,
    guide:{warnings:[],errors:[],version:"2.0"},resume:{sections:[],headline:"",summary:"",contact:{name:"Ada"}}
  }]});
  render(<MemoryRouter><LibraryScreen/></MemoryRouter>);
  expect(await screen.findByText(/Profile or guide changed/)).toBeInTheDocument();
  fireEvent.click(screen.getByText("Review or replace"));
  fireEvent.change(screen.getByLabelText("Role family"),{target:{value:"AI Engineer"}});
  expect(request).toHaveBeenCalledTimes(1);
  fireEvent.click(screen.getByText("Approve resume"));
  expect(request).toHaveBeenCalledWith("/profiles/4/library",expect.objectContaining({method:"POST",body:expect.stringContaining('"previous_id":7')}));
});
