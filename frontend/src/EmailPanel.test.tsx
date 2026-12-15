import {render,screen,fireEvent,waitFor} from "@testing-library/react";
import {MemoryRouter} from "react-router-dom";
import {request} from "./api";
import EmailPanel, {gmailUrl} from "./EmailPanel";

vi.mock("./api",()=>({request:vi.fn(),jsonInit:(method:string, body:unknown)=>({method,body:JSON.stringify(body)})}));

it("encodes Gmail fields without injecting other recipients",()=>{
  const email={email:"hi+team@acme.com",subject:"A & B",body:"Hi,\n&cc=other@example.org"};
  const url=new URL(gmailUrl(email));
  expect(url.host).toBe("mail.google.com");
  expect(url.searchParams.get("body")).toBe(email.body);
  expect(url.searchParams.get("to")).toBe(email.email);
  expect(url.searchParams.has("cc")).toBe(false);
});

it("opens a local draft without looking up Hunter contacts or marking it sent",async()=>{
  vi.mocked(request).mockResolvedValue({history:{},domain:"acme.com",credits:0,hunter:false,
    contacts:[{email:"test@acme.com",subject:"Intro",body:"Hi",origin:"Manual",name:"Casey",role:"Recruiter"}]});
  render(<MemoryRouter><EmailPanel id={4}/></MemoryRouter>);
  expect(await screen.findByText(/Look up with Hunter/)).toBeDisabled();
  fireEvent.change(screen.getByLabelText("Message"),{target:{value:"Hello Casey"}});
  expect(screen.getByText("Open in Gmail").getAttribute("href")).toContain("Hello+Casey");
  expect(request).toHaveBeenCalledTimes(1);
  fireEvent.click(screen.getByText("Save draft"));
  await waitFor(()=>expect(request).toHaveBeenCalledTimes(2));
  expect(await screen.findByText("Draft saved.")).toBeInTheDocument();
});
